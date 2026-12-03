# -*- coding: utf-8 -*-
"""基础数据：试剂分类、供应商、试剂档案"""
import os
import re
import uuid
from datetime import datetime
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app, jsonify
from flask_login import login_required, current_user
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.reagent import Category, Supplier, Reagent, StorageLocation
from app.models.stock import (StockIn, Inventory, StockOut, ReagentPack, PackUse)
from app.models.udi import UdiProduct
from app.services import udi_service
from app.utils.paging import paginate_query
from app.utils.permission import manager_required
from app.utils.common import log_operation

basic_bp = Blueprint("basic", __name__)

CERT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "instance", "certs")
os.makedirs(CERT_DIR, exist_ok=True)
ALLOWED_IMG = {".png", ".jpg", ".jpeg", ".bmp"}


def _udi_prefill() -> dict:
    """从入库页扫码跳来时携带的 UDI 信息（名称/规格/注册证/注册人）用于预填新增弹窗。"""
    spec = (request.args.get("spec") or "").strip()[:255]
    reg_no = (request.args.get("reg_no") or "").strip()[:200]
    registrant = (request.args.get("registrant") or "").strip()[:200]

    # 兼容旧版链接：href 里的 "&reg_no=" / "&registrant=" 被 HTML 当实体解析成 "®..."，
    # 分隔符一丢，这两段就并进了 spec。这里按 ® 切开还原。
    if "®" in spec:
        head, *tails = spec.split("®")
        spec = head.strip()
        for seg in tails:
            if seg.startswith("_no=") and not reg_no:
                reg_no = seg[4:].strip()[:200]
            elif seg.startswith("istrant=") and not registrant:
                registrant = seg[8:].strip()[:200]
    else:
        for key, mark in (("reg_no", "&reg_no="), ("registrant", "&registrant=")):
            if mark in spec:
                head, _, rest = spec.partition(mark)
                spec = head.strip()
                val = rest.split("&")[0].strip()[:200]
                if key == "reg_no" and not reg_no:
                    reg_no = val
                elif key == "registrant" and not registrant:
                    registrant = val

    def _tidy(text: str, limit: int) -> str:
        """清掉实体残留与误吞的分隔符，避免把 "100测试/盒®_no=..." 这类脏值预填进档案。"""
        text = re.sub(r"&#\d+;?", " ", text or "").replace("&amp;", "&").strip()
        for mark in ("&reg", "_no=", "istrant=", "udi_di=", "_di="):
            idx = text.find(mark)
            if idx > 0:
                text = text[:idx].strip()
        return text[:limit]

    return {
        "open": bool(request.args.get("new")),
        "name": _tidy(request.args.get("name") or "", 200),
        "spec": _tidy(spec, 255),
        "reg_no": _tidy(reg_no, 200),
        "registrant": _tidy(registrant, 200),
        "udi_di": (request.args.get("udi_di") or "").strip()[:32],
        "udi": (request.args.get("udi") or "").strip()[:512],
    }


def save_cert_file(file):
    """保存上传的证件图片，返回文件名；无文件返回 None"""
    if not file or not file.filename:
        return None
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_IMG:
        flash("证件图片仅支持 PNG/JPG 格式", "danger")
        return None
    fname = f"cert_{uuid.uuid4().hex[:12]}{ext}"
    file.save(os.path.join(CERT_DIR, fname))
    return fname


# ===================== 试剂分类 =====================
@basic_bp.route("/category")
@login_required
def category_list():
    keyword = request.args.get("keyword", "").strip()
    query = Category.query
    if keyword:
        query = query.filter(Category.name.like(f"%{keyword}%"))
    items = query.order_by(Category.sort.asc(), Category.id.asc()).all()
    return render_template("basic/category.html", items=items, keyword=keyword)


@basic_bp.route("/category/save", methods=["POST"])
@login_required
@manager_required
def category_save():
    cid = request.form.get("id")
    name = request.form.get("name", "").strip()
    sort = request.form.get("sort", 0) or 0
    if not name:
        flash("分类名称不能为空", "danger")
        return redirect(url_for("basic.category_list"))

    if cid:
        obj = db.session.get(Category, int(cid))
        obj.name, obj.sort = name, int(sort)
        log_operation("基础数据", f"修改试剂分类：{name}")
    else:
        obj = Category(name=name, sort=int(sort))
        db.session.add(obj)
        log_operation("基础数据", f"新增试剂分类：{name}")
    db.session.commit()
    flash("保存成功", "success")
    return redirect(url_for("basic.category_list"))


@basic_bp.route("/category/delete", methods=["POST"])
@login_required
@manager_required
def category_delete():
    cid = int(request.form.get("id"))
    obj = db.session.get(Category, cid)
    if not obj:
        flash("该分类不存在", "danger")
    elif obj.reagents:
        flash(f"分类「{obj.name}」下仍有试剂，无法删除", "danger")
    else:
        name = obj.name
        try:
            db.session.delete(obj)
            db.session.commit()
            log_operation("基础数据", f"删除试剂分类：{name}")
            flash("删除成功", "success")
        except IntegrityError:
            db.session.rollback()
            flash("该分类仍被其他数据引用，无法删除", "danger")
    return redirect(url_for("basic.category_list"))


# ===================== 供应商 =====================
@basic_bp.route("/supplier")
@login_required
def supplier_list():
    keyword = request.args.get("keyword", "").strip()
    query = Supplier.query
    if keyword:
        query = query.filter(Supplier.name.like(f"%{keyword}%"))
    items = query.order_by(Supplier.id.desc()).all()
    return render_template("basic/supplier.html", items=items, keyword=keyword)


@basic_bp.route("/supplier/save", methods=["POST"])
@login_required
@manager_required
def supplier_save():
    sid = request.form.get("id")
    data = {
        "name": request.form.get("name", "").strip(),
        "contact": request.form.get("contact", "").strip(),
        "phone": request.form.get("phone", "").strip(),
        "address": request.form.get("address", "").strip(),
        "license_no": request.form.get("license_no", "").strip(),
        "supplier_type": request.form.get("supplier_type", "经销商").strip() or "经销商",
        "status": int(request.form.get("status", 1)),
        "remark": request.form.get("remark", "").strip(),
    }
    # 许可证有效期
    exp = request.form.get("license_expire_date", "").strip()
    data["license_expire_date"] = datetime.strptime(exp, "%Y-%m-%d").date() if exp else None
    if not data["name"]:
        flash("供应商名称不能为空", "danger")
        return redirect(url_for("basic.supplier_list"))

    # 证件图片
    cert = save_cert_file(request.files.get("cert_image"))

    if sid:
        obj = db.session.get(Supplier, int(sid))
        for k, v in data.items():
            setattr(obj, k, v)
        if cert:
            obj.cert_image = cert
        log_operation("基础数据", f"修改供应商：{data['name']}")
    else:
        if cert:
            data["cert_image"] = cert
        obj = Supplier(**data)
        db.session.add(obj)
        log_operation("基础数据", f"新增供应商：{data['name']}")
    db.session.commit()
    flash("保存成功", "success")
    return redirect(url_for("basic.supplier_list"))


@basic_bp.route("/supplier/delete", methods=["POST"])
@login_required
@manager_required
def supplier_delete():
    sid = int(request.form.get("id"))
    obj = db.session.get(Supplier, sid)
    if not obj:
        flash("该供应商不存在", "danger")
    elif StockIn.query.filter_by(supplier_id=sid).first():
        flash(f"供应商「{obj.name}」存在入库记录，无法删除，建议改为停用", "danger")
    else:
        name = obj.name
        try:
            db.session.delete(obj)
            db.session.commit()
            log_operation("基础数据", f"删除供应商：{name}")
            flash("删除成功", "success")
        except IntegrityError:
            db.session.rollback()
            flash("该供应商仍被其他数据引用，无法删除", "danger")
    return redirect(url_for("basic.supplier_list"))


# ===================== 存放位置 =====================
@basic_bp.route("/location")
@login_required
def location_list():
    keyword = request.args.get("keyword", "").strip()
    query = StorageLocation.query
    if keyword:
        query = query.filter(StorageLocation.name.like(f"%{keyword}%"))
    items = query.order_by(StorageLocation.sort.asc(), StorageLocation.id.asc()).all()
    return render_template("basic/location.html", items=items, keyword=keyword)


@basic_bp.route("/location/save", methods=["POST"])
@login_required
@manager_required
def location_save():
    lid = request.form.get("id")
    name = request.form.get("name", "").strip()
    sort = request.form.get("sort", 0) or 0
    status = int(request.form.get("status", 1) or 1)
    remark = request.form.get("remark", "").strip()
    if not name:
        flash("位置名称不能为空", "danger")
        return redirect(url_for("basic.location_list"))

    if lid:
        obj = db.session.get(StorageLocation, int(lid))
        obj.name, obj.sort, obj.status, obj.remark = name, int(sort), status, remark
        log_operation("基础数据", f"修改存放位置：{name}")
    else:
        obj = StorageLocation(name=name, sort=int(sort), status=status, remark=remark)
        db.session.add(obj)
        log_operation("基础数据", f"新增存放位置：{name}")
    db.session.commit()
    flash("保存成功", "success")
    return redirect(url_for("basic.location_list"))


@basic_bp.route("/location/delete", methods=["POST"])
@login_required
@manager_required
def location_delete():
    lid = int(request.form.get("id"))
    obj = db.session.get(StorageLocation, lid)
    if not obj:
        flash("该存放位置不存在", "danger")
        return redirect(url_for("basic.location_list"))
    name = obj.name
    if StockIn.query.filter_by(storage_location=name).first():
        flash(f"位置「{name}」已被入库记录使用，无法删除，建议改为停用", "danger")
    else:
        try:
            db.session.delete(obj)
            db.session.commit()
            log_operation("基础数据", f"删除存放位置：{name}")
            flash("删除成功", "success")
        except IntegrityError:
            db.session.rollback()
            flash("该位置仍被其他数据引用，无法删除", "danger")
    return redirect(url_for("basic.location_list"))


# ===================== 试剂档案 =====================
@basic_bp.route("/reagent")
@login_required
def reagent_list():
    keyword = request.args.get("keyword", "").strip()
    category_id = request.args.get("category_id", "").strip()
    if category_id and not category_id.isdigit():
        category_id = ""
    mfr = request.args.get("mfr", "")
    query = Reagent.query
    if keyword:
        query = query.filter(Reagent.name.like(f"%{keyword}%"))
    if category_id:
        query = query.filter(Reagent.category_id == int(category_id))
    if mfr:
        query = query.filter(Reagent.registrant == mfr)
    pagination = paginate_query(
        query.options(selectinload(Reagent.packs)).order_by(Reagent.id.desc()),
        per_page=20)
    categories = Category.query.order_by(Category.sort).all()
    all_categories = categories   # 全量分类：供新增/编辑弹窗使用，不受厂家筛选影响
    # 厂家与分类的对应关系（供前端“选分类后厂家下拉自动筛选”使用）
    mfr_cat_rows = db.session.query(
        Reagent.registrant, Reagent.category_id).filter(
        Reagent.registrant != None, Reagent.registrant != '').distinct().all()
    mfr_cat_map = {}
    for name, cat_id in mfr_cat_rows:
        mfr_cat_map.setdefault(name, set()).add(str(cat_id) if cat_id else "")
    all_manufacturers = sorted(mfr_cat_map.keys())
    # 厂家下拉给出全集，由 data-cats + 前端联动决定可见范围（服务端仍按 category_id 过滤列表）
    manufacturers = all_manufacturers
    mfr_cat_map = {k: sorted(v) for k, v in mfr_cat_map.items()}
    # 每条试剂已绑定的产品标识（DI），供编辑弹窗显示与追加
    di_map = {}
    for di, rid in db.session.query(UdiProduct.di, UdiProduct.reagent_id).filter(
            UdiProduct.reagent_id != None).all():
        di_map.setdefault(rid, []).append(di)
    # 分类下拉一律给全量，筛选区「分类↔厂家」的收敛交给前端双向联动，
    # 这样选厂家时分类也会跟着收敛，而不是只有选分类才收敛厂家
    return render_template("basic/reagent.html", items=pagination.items,
                           pagination=pagination,
                           categories=all_categories, all_categories=all_categories,
                           manufacturers=manufacturers,
                           mfr_cat_map=mfr_cat_map,
                           di_map=di_map,
                           keyword=keyword, category_id=category_id, mfr=mfr,
                           prefill=_udi_prefill())


@basic_bp.route("/reagent/save", methods=["POST"])
@login_required
@manager_required
def reagent_save():
    rid = request.form.get("id")
    data = {
        "name": request.form.get("name", "").strip(),
        "category_id": request.form.get("category_id") or None,
        "spec": request.form.get("spec", "").strip(),
        "unit": request.form.get("unit", "盒").strip() or "盒",
        "pack_size": int(request.form.get("pack_size", 1) or 1),
        "small_unit": request.form.get("small_unit", "瓶").strip() or "瓶",
        "min_stock": int(request.form.get("min_stock", 10) or 0),
        "min_stock_unit": Reagent.MIN_UNIT_UNIT
        if request.form.get("min_stock_unit") == Reagent.MIN_UNIT_UNIT
        else Reagent.MIN_UNIT_PACK,
        "expire_warning_days": int(request.form.get("expire_warning_days", 90) or 0),
        "storage_condition": request.form.get("storage_condition", Reagent.STORAGE_COOL),
        "is_hazard": 1 if request.form.get("is_hazard") else 0,
        "status": 1 if request.form.get("status") else 0,
        "reg_no": request.form.get("reg_no", "").strip(),
        "registrant": request.form.get("registrant", "").strip(),
        "agent": request.form.get("agent", "").strip(),
        "remark": request.form.get("remark", "").strip(),
    }
    exp = request.form.get("reg_expire_date", "").strip()
    data["reg_expire_date"] = datetime.strptime(exp, "%Y-%m-%d").date() if exp else None
    if not data["name"]:
        flash("试剂名称不能为空", "danger")
        return redirect(url_for("basic.reagent_list"))

    cert = save_cert_file(request.files.get("cert_image"))

    if rid:
        obj = db.session.get(Reagent, int(rid))
        for k, v in data.items():
            setattr(obj, k, v)
        if cert:
            obj.cert_image = cert
        log_operation("基础数据", f"修改试剂档案：{data['name']}")
    else:
        if cert:
            data["cert_image"] = cert
        obj = Reagent(**data)
        db.session.add(obj)
        log_operation("基础数据", f"新增试剂档案：{data['name']}")
    db.session.commit()

    # 扫码建档闭环：记住这个 UDI 码
    # 从入库页跳来建档（from_stock_in=1）→ 回入库页自动重扫，省去再扫一次；
    # 在试剂档案页自己扫码建档 → 留在档案列表，不把人甩到入库页
    udi_di = (request.form.get("udi_di", "") or "").strip()[:32]
    udi_code = (request.form.get("udi", "") or "").strip()[:512]
    if udi_di and not rid:
        udi_service.bind_reagent(udi_di, obj.id)
        if (request.form.get("from_stock_in") or "").strip() == "1":
            flash("已保存，并记住该产品标识；下面是入库页，已自动重新识别这条试剂。", "success")
            return redirect(url_for("stock_in.in_add", udi=(udi_code or udi_di)))
        flash(f"已保存，并记住产品标识 {udi_di}；以后扫这盒试剂会自动对上本档案。", "success")
        return redirect(url_for("basic.reagent_list"))

    # 手工补录产品标识：老档案后来才有盒码，扫一次码或手输 DI 即绑定，下次扫码自动选中
    added, skipped = [], []
    for raw in re.split(r"[,，、;；\s]+", request.form.get("udi_di_new", "") or ""):
        di, err = udi_service.normalize_di(raw)
        if not raw.strip():
            continue
        if di:
            udi_service.bind_reagent(di, obj.id)
            added.append(di)
        else:
            skipped.append(f"「{raw.strip()}」（{err}）")
    if added:
        flash("已记住产品标识：" + "、".join(added) + "，以后扫到这盒试剂会自动对上本档案。", "success")
    if skipped:
        flash("以下没记：" + "；".join(skipped), "warning")

    flash("保存成功", "success")
    return redirect(url_for("basic.reagent_list"))


@basic_bp.route("/reagent/unbind-di", methods=["POST"])
@login_required
@manager_required
def reagent_unbind_di():
    """解除某个产品标识(DI)与本档案的绑定：UDI 扫错试剂、绑到了错误档案时用。"""
    rid = request.form.get("id", type=int)
    di = (request.form.get("di", "") or "").strip()
    obj = db.session.get(Reagent, rid) if rid else None
    if obj is None or not di:
        return jsonify({"ok": False, "msg": "参数不完整，请刷新页面重试"}), 400
    prod = UdiProduct.query.filter_by(di=di, reagent_id=obj.id).first()
    if prod is None:
        return jsonify({"ok": False, "msg": "这条产品标识没有绑在本档案上，可能已被别处改绑"}), 400
    prod.reagent_id = None
    db.session.commit()
    log_operation("基础数据", f"解除产品标识绑定：{di} ← {obj.name}")
    return jsonify({"ok": True, "di": di, "remaining": udi_service.bound_dis(obj.id)})


@basic_bp.route("/reagent/delete", methods=["POST"])
@login_required
@manager_required
def reagent_delete():
    rid = int(request.form.get("id"))
    obj = db.session.get(Reagent, rid)
    history = (Inventory.query.filter_by(reagent_id=rid).first()
               or ReagentPack.query.filter_by(reagent_id=rid).first()
               or StockIn.query.filter_by(reagent_id=rid).first()
               or StockOut.query.filter_by(reagent_id=rid).first()
               or PackUse.query.filter_by(reagent_id=rid).first())
    if not obj:
        flash("该试剂不存在", "danger")
    elif history:
        flash(f"试剂「{obj.name}」存在库存或出入库/使用记录，无法删除，建议改为停用", "danger")
    else:
        name = obj.name
        # UDI 产品库的 reagent_id 是指向本档案的外键：删档案前先解绑。
        # 否则一条出入库记录都没有、只是绑过 DI 的档案也会被外键拦住，
        # 报成“仍被其他数据引用”，用户无从下手。
        unbound = UdiProduct.query.filter_by(reagent_id=rid).count()
        for prod in UdiProduct.query.filter_by(reagent_id=rid).all():
            prod.reagent_id = None
        try:
            db.session.delete(obj)
            db.session.commit()
            log_operation("基础数据", f"删除试剂档案：{name}")
            flash("删除成功" + (f"，已同时解除 {unbound} 个产品标识(UDI)绑定" if unbound else ""),
                  "success")
        except IntegrityError:
            db.session.rollback()
            flash("该试剂仍被其他数据引用，无法删除，建议改为停用", "danger")
    return redirect(url_for("basic.reagent_list"))


@basic_bp.route("/cert/<path:fname>")
@login_required
def view_cert(fname):
    """查看证件图片"""
    from flask import send_from_directory
    return send_from_directory(CERT_DIR, fname)
