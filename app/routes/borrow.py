# -*- coding: utf-8 -*-
"""试剂借还：向外院借入 / 借给外院。

为什么单开一套台账：
- 借来的试剂不是本院采购，混进正常入库会把成本、库存和 UDI 扫码搞乱
- 借出/归还是往来关系，不是本院消耗，混进正常出库会让消耗报表失真

和正常出入库的边界：
- 借入默认只登记台账、不进库存；真要用时点「领用入库」，才生成一张已审核入库单
- 借出不扣减本院库存（试剂只是临时在外院周转，回来还是本院的）
"""
from datetime import datetime, date
import json

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, abort)
from flask_login import login_required, current_user
from sqlalchemy import or_, func

from app.extensions import db
from app.models.borrow import BorrowOrder, BorrowItem
from app.models.reagent import Reagent
from app.models.stock import Inventory, ReagentPack
from app.services import stock_service
from app.utils.paging import paginate_query
from app.utils.permission import manager_required
from app.utils.common import log_operation, export_excel, send_excel

borrow_bp = Blueprint("borrow", __name__)


def _parse_date(raw):
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _parse_int(raw, default=0):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _next_order_no(direction):
    """借还单号：借入 JR20261204-0001 / 借出 JC20261204-0001，当天流水号自增。"""
    head = "%s%s-" % ("JR" if direction == "in" else "JC",
                      date.today().strftime("%Y%m%d"))
    last = (BorrowOrder.query
            .filter(BorrowOrder.order_no.like(head + "%"))
            .order_by(BorrowOrder.order_no.desc()).first())
    seq = 1
    if last:
        try:
            seq = int(last.order_no.rsplit("-", 1)[1]) + 1
        except (IndexError, ValueError):
            seq = 1
    return "%s%04d" % (head, seq)


def _collect_items(form):
    """把表单里的多条明细收集成 BorrowItem 列表（未入库）"""
    rows = _form_rows(form)
    items, errors = [], []
    for idx, row in enumerate(rows):
        rid = row["reagent_id"]
        name = row["name"]
        reagent = db.session.get(Reagent, rid) if rid else None
        if reagent is not None:
            # 选了档案就以档案为准，名称/规格/单位自动补齐
            name = name or reagent.name
            spec = reagent.spec or ""
            unit = reagent.unit or "盒"
        else:
            spec = row["spec"]
            unit = row["unit"] or "盒"
        if not name and not rid:
            continue                      # 空行跳过
        if not name:
            name = "（未填写名称）"
        qty = row["qty"]
        if qty <= 0:
            errors.append(f"第 {idx + 1} 行「{name}」数量必须大于 0")
            continue
        items.append(BorrowItem(
            reagent_id=rid or None,
            reagent_name=name,
            spec=spec,
            batch_no=row["batch"] or None,
            expire_date=_parse_date(row["expire"]),
            quantity=qty,
            unit=unit,
            serial_no=row["serial"] or None,
        ))
    return items, errors


def _add_back_inventory(pack):
    """把一盒加回在库汇总（归还原物时用，按 试剂+批号 累加）"""
    inv = Inventory.query.filter_by(reagent_id=pack.reagent_id,
                                    batch_no=pack.batch_no).first()
    if inv:
        inv.quantity = (inv.quantity or 0) + 1
    else:
        db.session.add(Inventory(reagent_id=pack.reagent_id,
                                 batch_no=pack.batch_no,
                                 expire_date=pack.expire_date,
                                 quantity=1,
                                 storage_location=pack.storage_location or ""))


def _cut_inventory(packs):
    """按批次扣减在库汇总，扣到 0 就删行（与出库确认同一口径）"""
    cnt = {}
    for p in packs:
        cnt[(p.reagent_id, p.batch_no)] = cnt.get((p.reagent_id, p.batch_no), 0) + 1
    for (rid, bn), n in cnt.items():
        inv = Inventory.query.filter_by(reagent_id=rid, batch_no=bn).first()
        if not inv:
            continue
        inv.quantity = max(0, (inv.quantity or 0) - n)
        if inv.quantity <= 0:
            db.session.delete(inv)


def _lend_out_item(item, order):
    """借出：按效期先进先出锁定在库整盒，状态转「已借出」并扣减在库汇总"""
    packs = stock_service.pick_in_stock_packs(item.reagent_id, item.quantity)
    if not packs:
        avail = stock_service.available_in_stock_boxes(item.reagent_id)
        raise ValueError(
            f"「{item.reagent_name}」在库整盒不够（当前 {avail} 盒，"
            f"要借出 {item.quantity} 盒）")
    now = datetime.now()
    for p in packs:
        p.status = ReagentPack.STATUS_LENT
        p.receiver = order.hospital
        p.issued_time = now
    _cut_inventory(packs)

    item.pack_barcodes = ",".join(p.barcode for p in packs)
    batches = []
    for p in packs:
        if p.batch_no not in batches:
            batches.append(p.batch_no)
    item.batch_no = ",".join(batches)[:50]
    item.expire_date = min(p.expire_date for p in packs)


def _return_lent_packs(item, n):
    """归还 n 盒：把这些条码盒从「已借出」恢复为在库，并把库存加回"""
    if n <= 0 or not item.pack_list:
        return 0
    start = item.returned_qty or 0
    done = 0
    for bc in item.pack_list[start:start + n]:
        pack = ReagentPack.query.filter_by(barcode=bc).first()
        if pack is None or pack.status != ReagentPack.STATUS_LENT:
            continue
        pack.status = ReagentPack.STATUS_IN_STOCK
        pack.receiver = None
        pack.receiver_id = None
        pack.issued_time = None
        _add_back_inventory(pack)
        done += 1
    return done


def _form_rows(form):
    """把表单明细整理成可直接回填页面的字典列表"""
    reagent_ids = form.getlist("item_reagent_id")
    names = form.getlist("item_name")
    specs = form.getlist("item_spec")
    batches = form.getlist("item_batch")
    expires = form.getlist("item_expire")
    qtys = form.getlist("item_qty")
    units = form.getlist("item_unit")
    serials = form.getlist("item_serial")

    def cell(lst, idx):
        return (lst[idx] or "").strip() if idx < len(lst) else ""

    rows = []
    for idx in range(len(names)):
        rows.append({
            "reagent_id": _parse_int(cell(reagent_ids, idx), 0),
            "name": cell(names, idx),
            "spec": cell(specs, idx),
            "batch": cell(batches, idx),
            "expire": cell(expires, idx),
            "qty": _parse_int(cell(qtys, idx), 0),
            "unit": cell(units, idx),
            "serial": cell(serials, idx),
        })
    return rows


def _render_add(direction, reagents, form=None, rows=None):
    avail = {}
    if direction == "out":
        pairs = (db.session.query(ReagentPack.reagent_id,
                                  func.count(ReagentPack.id))
                 .filter(ReagentPack.status == ReagentPack.STATUS_IN_STOCK)
                 .group_by(ReagentPack.reagent_id).all())
        avail = {rid: n for rid, n in pairs}
    return render_template(
        "borrow/add.html", direction=direction, reagents=reagents,
        today=date.today(), form=form,
        reagents_json=json.dumps(
            [{"id": r.id, "name": r.name, "spec": r.spec or "",
              "unit": r.unit or "盒", "avail": avail.get(r.id, 0)}
             for r in reagents], ensure_ascii=False),
        init_rows_json=json.dumps(rows or [], ensure_ascii=False))


@borrow_bp.route("/")
@login_required
def borrow_list():
    keyword = (request.args.get("keyword") or "").strip()
    direction = request.args.get("direction") or ""
    status = request.args.get("status") or ""

    q = BorrowOrder.query
    if keyword:
        like = f"%{keyword}%"
        q = q.filter(or_(BorrowOrder.hospital.like(like),
                         BorrowOrder.order_no.like(like),
                         BorrowOrder.contact.like(like)))
    if direction in ("in", "out"):
        q = q.filter(BorrowOrder.direction == direction)
    if status == "overdue":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_PENDING,
                     BorrowOrder.due_date.isnot(None),
                     BorrowOrder.due_date < date.today())
    elif status == "pending":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_PENDING)
    elif status == "returned":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_RETURNED)

    pagination = paginate_query(q.order_by(BorrowOrder.id.desc()), per_page=20)
    return render_template("borrow/list.html", pagination=pagination,
                           keyword=keyword, direction=direction, status=status)


@borrow_bp.route("/add", methods=["GET", "POST"])
@login_required
def borrow_add():
    direction = request.values.get("direction") or "in"
    if direction not in ("in", "out"):
        direction = "in"
    reagents = (Reagent.query.filter_by(status=1)
                .order_by(Reagent.name).all())

    if request.method == "POST":
        form = request.form
        hospital = (form.get("hospital") or "").strip()
        borrow_date = _parse_date(form.get("borrow_date")) or date.today()
        due_date = _parse_date(form.get("due_date"))
        items, errors = _collect_items(form)

        if not hospital:
            errors.insert(0, "请填写对方医院名称")
        if due_date and due_date < borrow_date:
            errors.insert(0, "计划归还日期不能早于借入/借出日期")
        if not items:
            errors.append("至少填写一条试剂明细")
        if direction == "out" and any(not i.reagent_id for i in items):
            errors.append("借出请从本院试剂档案里选择试剂（手填名称的只能用于借入）")

        if errors:
            for e in errors:
                flash(e, "danger")
            return _render_add(direction, reagents, form=form,
                               rows=_form_rows(form))

        order = BorrowOrder(
            order_no=_next_order_no(direction),
            direction=direction,
            hospital=hospital,
            contact=(form.get("contact") or "").strip() or None,
            phone=(form.get("phone") or "").strip() or None,
            borrow_date=borrow_date,
            due_date=due_date,
            reason=(form.get("reason") or "").strip() or None,
            remark=(form.get("remark") or "").strip() or None,
            operator_id=current_user.id,
        )
        db.session.add(order)
        db.session.flush()

        # 借出即扣库存：按效期先进先出锁定在库整盒，盒状态转「已借出」
        if direction == "out":
            try:
                for it in items:
                    it.order_id = order.id
                    _lend_out_item(it, order)
            except ValueError as exc:
                db.session.rollback()
                flash(str(exc), "danger")
                return _render_add(direction, reagents, form=form,
                                   rows=_form_rows(form))

        for it in items:
            it.order_id = order.id
            db.session.add(it)
        db.session.commit()

        log_operation("试剂借还",
                      f"{order.type_text}登记：{order.order_no} {hospital} "
                      f"{len(items)} 条共 {order.total_qty} {items[0].unit}")
        flash(f"{order.type_text}单 {order.order_no} 已保存，"
              f"计划归还：{order.due_date.strftime('%Y-%m-%d') if order.due_date else '未填'}",
              "success")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))

    return _render_add(direction, reagents)


@borrow_bp.route("/<int:oid>")
@login_required
def borrow_detail(oid):
    order = db.session.get(BorrowOrder, oid)
    if order is None:
        abort(404)
    return render_template("borrow/detail.html", order=order, today=date.today())


@borrow_bp.route("/<int:oid>/return", methods=["POST"])
@login_required
def borrow_return(oid):
    order = db.session.get(BorrowOrder, oid)
    if order is None:
        abort(404)
    if order.status == BorrowOrder.STATUS_RETURNED:
        flash("这单已经全部归还了", "warning")
        return redirect(url_for("borrow.borrow_detail", oid=oid))

    return_date = _parse_date(request.form.get("return_date")) or date.today()
    restored = 0
    for item in order.items:
        raw = request.form.get(f"returned_{item.id}")
        if raw is None or str(raw).strip() == "":
            continue
        n = _parse_int(raw, 0)
        new_qty = max(0, min(item.quantity or 0, n))
        delta = new_qty - (item.returned_qty or 0)
        if delta > 0:
            # 借出的单：还回来的盒逐盒恢复在库，库存随之加回
            restored += _return_lent_packs(item, delta)
        item.returned_qty = new_qty

    if order.fully_returned:
        order.status = BorrowOrder.STATUS_RETURNED
        order.return_date = return_date
        msg = "已全部归还，单据关闭"
    else:
        order.status = BorrowOrder.STATUS_PENDING
        msg = f"已登记归还，还剩 {order.pending_qty} 未还"
    if restored:
        msg += f"；{restored} 盒已恢复在库、库存已加回"
    db.session.commit()
    log_operation("试剂借还", f"{order.type_text}归还登记：{order.order_no} {msg}")
    flash(msg, "success")
    return redirect(url_for("borrow.borrow_detail", oid=oid))


@borrow_bp.route("/item/<int:iid>/stock-in", methods=["POST"])
@login_required
@manager_required
def borrow_item_stock_in(iid):
    """借入的试剂正式领用：生成一张已审核入库单，进入本院库存与条码盒"""
    item = db.session.get(BorrowItem, iid)
    if item is None:
        abort(404)
    order = item.order
    if order.direction != BorrowOrder.DIRECTION_IN:
        flash("只有「借入」的试剂才能领用入库", "danger")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))
    if item.stock_in_id:
        flash("这条明细已经领用入库过了", "warning")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))
    if not item.reagent_id:
        flash("这条明细没有关联本院试剂档案，请先在「试剂档案」建档，再回来领用入库", "danger")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))
    if not item.batch_no or not item.expire_date:
        flash("领用入库需要批号和有效期，请先补全这条明细", "danger")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))

    try:
        stock_in = stock_service.create_stock_in({
            "reagent_id": item.reagent_id,
            "batch_no": item.batch_no,
            "expire_date": item.expire_date,
            "quantity": item.quantity,
            "unit_price": 0,
            "verifier_id": current_user.id,
            "accept_status": "合格",
            "udi_di": item.di,
            "serial_no": item.serial_no,
            "remark": f"外院借入转库存：{order.order_no}（{order.hospital}）",
        }, current_user)
        stock_service.confirm_stock_in(stock_in, current_user)
    except ValueError as exc:
        flash(f"领用入库失败：{exc}", "danger")
        return redirect(url_for("borrow.borrow_detail", oid=order.id))

    item.stock_in_id = stock_in.id
    db.session.commit()
    log_operation("试剂借还",
                  f"借入转库存：{order.order_no} {item.reagent_name} → {stock_in.order_no}")
    flash(f"已领用入库：{stock_in.order_no}，"
          f"{item.quantity} {item.unit} 已计入本院库存", "success")
    return redirect(url_for("borrow.borrow_detail", oid=order.id))


@borrow_bp.route("/<int:oid>/delete", methods=["POST"])
@login_required
@manager_required
def borrow_delete(oid):
    order = db.session.get(BorrowOrder, oid)
    if order is None:
        abort(404)
    if any(i.stock_in_id for i in order.items):
        flash("这单已经有明细领用入库，不能删除；如登记有误请做归还登记或联系管理员改库", "danger")
        return redirect(url_for("borrow.borrow_detail", oid=oid))
    # 借出的单删之前把还没还的盒恢复在库，避免盒卡在「已借出」里
    back = 0
    for it in order.items:
        back += _return_lent_packs(it, len(it.lent_pack_list))
        it.returned_qty = it.quantity or 0
    no = order.order_no
    db.session.delete(order)
    db.session.commit()
    log_operation("试剂借还",
                  f"删除借还单：{no}" + (f"（{back} 盒借出试剂已恢复在库）" if back else ""))
    flash(f"借还单 {no} 已删除" + (f"，{back} 盒已恢复在库" if back else ""), "success")
    return redirect(url_for("borrow.borrow_list"))


@borrow_bp.route("/export")
@login_required
def borrow_export():
    keyword = (request.args.get("keyword") or "").strip()
    direction = request.args.get("direction") or ""
    status = request.args.get("status") or ""

    q = BorrowOrder.query
    if keyword:
        like = f"%{keyword}%"
        q = q.filter(or_(BorrowOrder.hospital.like(like),
                         BorrowOrder.order_no.like(like),
                         BorrowOrder.contact.like(like)))
    if direction in ("in", "out"):
        q = q.filter(BorrowOrder.direction == direction)
    if status == "overdue":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_PENDING,
                     BorrowOrder.due_date.isnot(None),
                     BorrowOrder.due_date < date.today())
    elif status == "pending":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_PENDING)
    elif status == "returned":
        q = q.filter(BorrowOrder.status == BorrowOrder.STATUS_RETURNED)

    headers = ["借还单号", "类型", "对方医院", "对接人", "联系电话",
               "借入/借出日期", "计划归还", "实际归还", "状态",
               "试剂", "规格", "批号", "有效期", "数量", "单位",
               "已归还", "未归还", "序列号", "借出盒条码", "事由", "备注"]
    rows = []
    for o in q.order_by(BorrowOrder.id.desc()).all():
        for it in o.items:
            rows.append([
                o.order_no, o.type_text, o.hospital, o.contact or "", o.phone or "",
                o.borrow_date.strftime("%Y-%m-%d") if o.borrow_date else "",
                o.due_date.strftime("%Y-%m-%d") if o.due_date else "",
                o.return_date.strftime("%Y-%m-%d") if o.return_date else "",
                o.status_text,
                it.reagent_name, it.spec or "", it.batch_no or "", it.expire_text,
                it.quantity, it.unit or "盒", it.returned_qty or 0, it.pending_qty,
                it.serial_no or "", it.pack_barcodes or "",
                o.reason or "", o.remark or "",
            ])
    path = export_excel("试剂借还台账", headers, rows,
                        f"试剂借还台账_{datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx")
    return send_excel(path, "试剂借还台账.xlsx")
