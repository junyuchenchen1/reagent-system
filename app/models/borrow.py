# -*- coding: utf-8 -*-
"""试剂借还模型：向别的医院临时借试剂 / 把试剂借给别的医院。

设计要点（与正常出入库严格分开）：
- 借入只是台账，不动本院正常库存（要上机时再点「领用入库」）
- 借出直接从本院**在库整盒**扣减：明细上记录锁定的盒条码（pack_barcodes），
  这些盒状态变为「已借出」；归还时按条码逐盒恢复在库，库存自动加回
- 借入领用入库后，明细上记 stock_in_id，可追溯到对应入库单
"""
from datetime import datetime, date

from app.extensions import db


class BorrowOrder(db.Model):
    """借还单（一单可含多条试剂）"""
    __tablename__ = "borrow_order"

    DIRECTION_IN = "in"      # 借入：别的医院借给我们
    DIRECTION_OUT = "out"    # 借出：我们借给别的医院
    DIRECTION_TEXT = {"in": "借入", "out": "借出"}

    STATUS_PENDING = 0
    STATUS_RETURNED = 1
    STATUS_TEXT = {0: "待归还", 1: "已归还"}

    id = db.Column(db.Integer, primary_key=True)
    order_no = db.Column(db.String(40), unique=True, index=True, comment="借还单号")
    direction = db.Column(db.String(4), nullable=False, default="in",
                          index=True, comment="in 借入 / out 借出")
    hospital = db.Column(db.String(100), nullable=False, comment="对方医院")
    contact = db.Column(db.String(50), comment="对接人")
    phone = db.Column(db.String(30), comment="联系电话")
    borrow_date = db.Column(db.Date, nullable=False, default=date.today, comment="借入/借出日期")
    due_date = db.Column(db.Date, comment="计划归还日期")
    return_date = db.Column(db.Date, comment="实际归还日期（全部还完才填）")
    status = db.Column(db.SmallInteger, default=0, index=True, comment="0待归还 1已归还")
    reason = db.Column(db.String(255), comment="事由（物流延迟/应急等）")
    remark = db.Column(db.String(255))
    operator_id = db.Column(db.Integer, db.ForeignKey("sys_user.id"), comment="登记人")
    create_time = db.Column(db.DateTime, default=datetime.now)

    operator = db.relationship("User", foreign_keys=[operator_id])
    items = db.relationship("BorrowItem", back_populates="order",
                            cascade="all, delete-orphan",
                            order_by="BorrowItem.id")

    @property
    def type_text(self):
        return self.DIRECTION_TEXT.get(self.direction, self.direction)

    @property
    def status_text(self):
        if self.is_overdue:
            return "已逾期"
        return self.STATUS_TEXT.get(self.status, "未知")

    @property
    def is_overdue(self):
        return (self.status == self.STATUS_PENDING and self.due_date
                and self.due_date < date.today())

    @property
    def days_left(self):
        """距计划归还还有几天（负数=已超期）"""
        if not self.due_date:
            return None
        return (self.due_date - date.today()).days

    @property
    def total_qty(self):
        return sum((i.quantity or 0) for i in self.items)

    @property
    def returned_qty(self):
        return sum((i.returned_qty or 0) for i in self.items)

    @property
    def pending_qty(self):
        return sum(i.pending_qty for i in self.items)

    @property
    def fully_returned(self):
        return bool(self.items) and all(i.pending_qty <= 0 for i in self.items)


class BorrowItem(db.Model):
    """借还单明细：一条试剂"""
    __tablename__ = "borrow_item"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer,
                         db.ForeignKey("borrow_order.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    reagent_id = db.Column(db.Integer, db.ForeignKey("reagent_info.id"),
                           comment="本院试剂档案（借入可能没有档案）")
    reagent_name = db.Column(db.String(150), nullable=False, comment="试剂名称")
    spec = db.Column(db.String(100), comment="规格")
    batch_no = db.Column(db.String(50), comment="批号")
    expire_date = db.Column(db.Date, comment="有效期")
    quantity = db.Column(db.Integer, default=1, comment="借出/借入数量")
    unit = db.Column(db.String(10), default="盒")
    returned_qty = db.Column(db.Integer, default=0, comment="已归还数量")
    serial_no = db.Column(db.String(64), comment="序列号（UDI 21）")
    di = db.Column(db.String(32), comment="产品标识（UDI DI）")
    stock_in_id = db.Column(db.Integer, db.ForeignKey("stock_in.id"),
                            comment="借入领用入库生成的入库单")
    pack_barcodes = db.Column(db.Text,
                              comment="借出时锁定的在库盒条码，逗号分隔")
    remark = db.Column(db.String(255))

    order = db.relationship("BorrowOrder", back_populates="items")
    reagent = db.relationship("Reagent", foreign_keys=[reagent_id])

    @property
    def pending_qty(self):
        return max(0, (self.quantity or 0) - (self.returned_qty or 0))

    @property
    def is_returned(self):
        return self.pending_qty <= 0

    @property
    def expire_text(self):
        return self.expire_date.strftime("%Y-%m-%d") if self.expire_date else ""

    @property
    def pack_list(self):
        """借出时锁定的盒条码列表"""
        return [b for b in (self.pack_barcodes or "").split(",") if b]

    @property
    def lent_pack_list(self):
        """仍在外面、尚未还回的盒条码（已还的前 returned_qty 个不算）"""
        return self.pack_list[self.returned_qty or 0:]

    @property
    def holds_stock(self):
        """这条明细是否占用了本院在库盒（借出才有）"""
        return bool(self.pack_list)
