# -*- coding: utf-8 -*-
"""Tab1 物品浏览：列表/卡片双视图 + 详情页 + 编辑模式（含图片管理）+ 新增子页面。

Phase 7：「➕ 新增物品」由独立 Tab 收进本 Tab——入口按钮在浏览态顶部，
新增表单/CSV 导入作为 add_item_mode 子页面渲染（与详情/编辑同级）。
"""
import os
import base64
import mimetypes
from datetime import date
import pandas as pd
import streamlit as st
import db
import repo
import i18n
from ui import add_tab
from imgutil import safe_image

try:
    from streamlit.runtime import get_instance as _st_get_instance
except Exception:  # 版本变动时退回 st.image 满宽显示
    _st_get_instance = None


# ==================== 导航来源记录 ====================
# 从某处（物品列表/卡片/容器详情/容器树详情）打开 item 详情或编辑后，
# 返回时回到"原页面/原位置"，而非固定落到物品列表顶层（A1 + 位置还原）。
# nav_origin 字段：
#   source: "items" | "container" | "tree"
#   item_id: 打开的那件物品 id（用于列表滚动 / 卡片定位还原）
#   view:    "list" | "card"（仅 items 来源）
#   card_page: 卡片页码（仅 items+card 来源）
#   container_detail_id / tree_detail_id: 来源容器/树详情的容器 id（用于跳回并恢复）
def _restore_nav_origin():
    """详情/编辑返回时，根据 nav_origin 还原到原页面与位置。"""
    orig = st.session_state.get("nav_origin")
    if not orig:
        return
    src = orig.get("source")
    if src == "items":
        if orig.get("view") == "card":
            st.session_state.view_mode = "card"   # 卡片视图返回须先切回卡片视图，否则会落到列表且锚点失效
            st.session_state.card_page = orig.get("card_page", st.session_state.get("card_page", 1))
            st.session_state.scroll_to_card = orig.get("item_id")
        else:
            st.session_state.restore_list_scroll = True
    elif src == "container":
        st.session_state.container_detail_id = orig.get("container_detail_id")
        st.session_state.scroll_to_container_item = orig.get("item_id")
        st.session_state.jump_to_tab = 5   # 容器管理 Tab 索引
    elif src == "tree":
        st.session_state.tree_detail_id = orig.get("tree_detail_id")
        st.session_state.scroll_to_container_item = orig.get("item_id")
        st.session_state.jump_to_tab = 4   # 容器树 Tab 索引


# ==================== 详情图片显示 ====================
# 显示尺寸用 CSS 约束（竖图高度上限 _DETAIL_IMG_MAX_H，等比缩放；横图高度
# 天然小于上限，宽度撑满列）。img 的 src 指向 media 存储里的原始文件：
# st.image(width=) 会经 image_to_url 在服务端重编码（正数宽度=缩放，负数
# 也会把超宽图压到容器上限），右键“在新标签页打开图像”拿到的是小图；
# media_file_mgr.add(路径) 按原字节入库（内容哈希去重），URL 即原图。
_DETAIL_IMG_MAX_H = 300


def _media_original_url(abs_path, tag):
    """返回 media 存储中的原图 URL：media_file_mgr.add(路径) 按文件原字节入库
    （内容哈希去重），服务端不做任何重编码，右键“新标签页打开图像”即原图。
    失败返回 None 由调用方兜底。tag 为纯 ASCII 坐标键（不能带盘符/路径字符）。"""
    if _st_get_instance is None:
        return None
    try:
        mgr = _st_get_instance().media_file_mgr
        ext = os.path.splitext(abs_path)[1].lower().lstrip('.')
        mime, _ = mimetypes.guess_type(abs_path)
        # avif/heic 在部分 Python/浏览器 mimetypes 缺失，显式兜底确保原图以正确 MIME 输出
        mime = mime or {'avif': 'image/avif', 'heic': 'image/heic'}.get(ext, 'image/jpeg')
        return mgr.add(abs_path, mime, tag)
    except Exception as e:
        db.logger.warning("取原图 URL 失败: %r", e, exc_info=True)
        return None


def _detail_img_style(single):
    """详情图 CSS：单张居中大图；多张缩略图左对齐、间距固定（不居中不铺满）。"""
    if single:
        return ("display:block;max-width:100%;max-height:600px;width:auto;"
                "height:auto;margin:0 auto;border-radius:8px")
    return ("max-height:%dpx;max-width:100%%;width:auto;height:auto;"
            "border-radius:8px" % _DETAIL_IMG_MAX_H)


def _no_image_markdown(label):
    """无图卡片本地占位块（替代外链 placeholder——离线/墙内会显示破图）：
    灰底圆角 + 图标 + 文案，高度与常见横图缩略图相当。"""
    return (f'<div style="display:flex;flex-direction:column;align-items:center;'
            f'justify-content:center;height:140px;border-radius:8px;gap:4px;'
            f'background:rgba(128,128,128,0.10);color:rgba(128,128,128,0.75);'
            f'font-size:0.85em">'
            f'<span style="font-size:32px;line-height:1">📦</span>'
            f'<span>{label}</span></div>')


# ==================== 删除对话框 ====================
# 注意：@st.dialog 的 title 参数在模块 import 时求值一次，不能直接用 i18n.t()
# （语言切换不重载模块）。因此标题用静态 emoji，语言化标题在 dialog 内部渲染。

@st.dialog("⚠️")
def confirm_delete(conn, item_id, item_name):
    st.subheader(i18n.t("items.confirm_delete_title"))
    st.write(i18n.t("items.confirm_delete_msg", name=item_name))
    col1, col2 = st.columns(2)
    with col1:
        if st.button(i18n.t("common.confirm_delete")):
            try:
                repo.delete_item(conn, item_id)
                st.toast(i18n.t("items.deleted", name=item_name), icon="🗑️")
                st.session_state.detail_item_id = None
                st.rerun()
            except Exception as e:
                db.logger.exception("删除物品失败")
                st.error(i18n.t("items.delete_fail", err=e))
                conn.rollback()
    with col2:
        if st.button(i18n.t("common.cancel")):
            st.rerun()


@st.dialog("⚠️")
def batch_delete_dialog(conn, item_ids):
    st.subheader(i18n.t("items.confirm_batch_title"))
    st.write(i18n.t("items.confirm_batch_msg", n=len(item_ids)))
    col1, col2 = st.columns(2)
    with col1:
        if st.button(i18n.t("items.confirm_batch_btn")):
            try:
                for item_id in item_ids:
                    repo.delete_item(conn, item_id)
                st.toast(i18n.t("items.batch_deleted", n=len(item_ids)), icon="🗑️")
                st.session_state.selected_indices = []
                st.rerun()
            except Exception as e:
                db.logger.exception("批量删除物品失败")
                st.error(i18n.t("items.batch_delete_fail", err=e))
                conn.rollback()
    with col2:
        if st.button(i18n.t("common.cancel")):
            st.rerun()


# ==================== 编辑模式 ====================

# 进入编辑模式：把物品当前值写入 session_state（控件带 key，rerun 后保留）
def start_edit(conn, item_id, container_options):
    item = repo.load_item_by_id(conn, item_id)
    if not item:
        return
    st.session_state.edit_item_no = item['item_no']
    st.session_state.edit_name = item['name']
    # 无容器的物品选中"未归档"占位（下拉首项，保存为 None），编辑不会悄悄挪进第一个容器
    cur_name = next((n for n, cid in container_options.items() if cid == item['container_id']),
                    i18n.t("items.unfiled"))
    st.session_state.edit_container_name = cur_name
    st.session_state.edit_no_date = not bool(item['purchase_date'])
    st.session_state.edit_purchase_date = (date.fromisoformat(item['purchase_date'])
                                           if item['purchase_date'] else date.today())
    st.session_state.edit_platform = item['platform']
    st.session_state.edit_order_no = item['order_no']
    st.session_state.edit_price = float(item['price'])
    st.session_state.edit_quantity = int(item['quantity']) if item.get('quantity') is not None else 1
    st.session_state.edit_unit = item['unit'] or ''
    st.session_state.edit_tags = item['tags']
    # 编辑框预填当前手动关联的编号（逗号分隔），保存时整体重建
    st.session_state.edit_related_items = ", ".join(
        r[1] for r in repo.load_related_items(conn, item_id))
    st.session_state.edit_features = item['features']
    st.session_state.edit_description = item['description']
    # 注意：edit_uploaded_files 是 file_uploader 的 key，禁止用 session_state 赋值（Streamlit 策略）
    st.session_state.edit_item_id = item_id
    st.session_state.detail_item_id = None


def render_edit_mode(conn, item_data, container_options):
    # 标题只保留动作文案（用户反馈：item_no/name 不上标题——下方表单的 ITEM No./Name
    # 字段里已有；旧文案 "✏️ 编辑物品: {no} - {name}" 冗长且截断风险大）
    st.subheader(i18n.t("items.edit_title"))
    with st.form("edit_item_form", clear_on_submit=False):
        # 逐行两列（与新增页同款）：每行行高取左右控件较大者，行起点严格对齐，
        # 不会因勾选框比输入框矮而错位。
        c1, c2 = st.columns(2)
        with c1:
            item_no = st.text_input(i18n.t("form.item_no"), key="edit_item_no")
        with c2:
            platform = st.text_input(i18n.t("form.platform"), key="edit_platform")
        c1, c2 = st.columns(2)
        with c1:
            name = st.text_input(i18n.t("form.name"), key="edit_name")
        with c2:
            order_no = st.text_input(i18n.t("form.order_no"), key="edit_order_no")
        c1, c2 = st.columns(2)
        with c1:
            # "未归档"占位在首项：无容器物品可继续留空，也可随时改挂容器
            cont_opts = [i18n.t("items.unfiled")] + list(container_options.keys())
            container_name = st.selectbox(i18n.t("form.container"), cont_opts,
                                          key="edit_container_name")
        with c2:
            price = st.number_input(i18n.t("form.price"), min_value=0.0, format="%.2f", step=0.1,
                                    key="edit_price")
        c1, c2 = st.columns(2)
        with c1:
            # 勾选框放日期上一行且紧贴日期。行高等高由 css_inject 的
            # .st-key-edit_no_date { margin-top: 0.75rem } 实现（probe21 实测：左格
            # 16+12+40=68px 与右格数量控件等高；markdown 占位 div 渲染不出高度，弃用）。
            # 无日期勾选框是保存语义；date_input 不能 disabled 联动（form 内控件
            # 变化不 rerun，禁用态不刷新，会出现“取消勾选仍不可填”）
            no_date = st.checkbox(i18n.t("common.no_date"), key="edit_no_date",
                                  help=i18n.t("common.no_date_help"))
        with c2:
            # 值由进入编辑时的 session_state 预填（render_edit_mode 开头 edit_quantity）；
            # 不能再传 value=，否则与 session_state 双重初始化，Streamlit 每轮渲染弹
            # 「created with a default value but also had its value set via the
            # Session State API」黄条（Price 无显式 value= 故不警告，同理）
            quantity = st.number_input(i18n.t("form.quantity"), min_value=1, step=1,
                                      key="edit_quantity")
        c1, c2 = st.columns(2)
        with c1:
            purchase_date = st.date_input(i18n.t("form.purchase_date"), key="edit_purchase_date")
        with c2:
            unit = st.text_input(i18n.t("form.unit"), key="edit_unit",
                                 placeholder=i18n.t("form.unit_ph"))
        c1, c2 = st.columns(2)
        with c1:
            related_items = st.text_input(i18n.t("form.related_items"), key="edit_related_items",
                                          help=i18n.t("form.related_help"))
        with c2:
            tags = st.text_input(i18n.t("form.tags"), key="edit_tags")
        features = st.text_area(i18n.t("form.features"), key="edit_features")
        description = st.text_area(i18n.t("form.description"), key="edit_description")

        col_btn1, col_btn2 = st.columns([1, 4])
        with col_btn1:
            submitted = st.form_submit_button(i18n.t("items.save_update"))
        with col_btn2:
            cancel = st.form_submit_button(i18n.t("items.cancel_edit"))

        if submitted:
            if not item_no or not name:
                st.error(i18n.t("form.required_msg"))
            elif repo.item_no_exists(conn, item_no, exclude_id=item_data['id']):
                st.error(i18n.t("items.item_no_taken", item_no=item_no))
            else:
                try:
                    # 图片不再随表单提交：编辑态的图片增删改在表单外即时生效
                    # （见下方图片管理区），故此处 uploaded_files 传 None
                    repo.update_item(conn, item_data['id'], item_no, name,
                                     container_options.get(container_name),   # 未归档占位 → None
                                     '' if no_date else purchase_date.strftime('%Y-%m-%d'),
                                     platform, order_no, price, features, description, tags,
                                     None, repo.parse_related_text(related_items),
                                     quantity, unit)
                    st.session_state.edit_item_id = None
                    _restore_nav_origin()   # A1：回到原页面/原位置
                    st.toast(i18n.t("items.updated"), icon="🎉")
                    st.rerun()
                except Exception as e:
                    db.logger.exception("更新物品失败")
                    st.error(i18n.t("items.update_fail", err=e))
                    conn.rollback()
        if cancel:
            st.session_state.edit_item_id = None
            _restore_nav_origin()   # A1：回到原页面/原位置
            st.rerun()

    # 图片管理区（放表单外，避免按钮触发表单提交丢数据；增/删/排序全部即时生效，
    # 不必点「更新物品」、更不必退出编辑态——加完图抬头就能调顺序）
    col_up, col_btn = st.columns([3, 1])
    with col_up:
        new_files = st.file_uploader(i18n.t("add.upload_images"),
                                     type=['jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'heic'],
                                     accept_multiple_files=True, key="edit_uploaded_files")
        st.caption(i18n.t("items.photo_hint"))
    with col_btn:
        # keyed 容器供 CSS 垂直居中（相对上传框），见 app.py .st-key-*_photo_add_btn
        with st.container(key="edit_photo_add_btn"):
            add_clicked = st.button(i18n.t("items.add_photos"), key="item_add_photos",
                                    use_container_width=True)
        if add_clicked:
            if not new_files:
                st.warning(i18n.t("items.no_photos_selected"))
            else:
                try:
                    n = repo.attach_item_images(conn, item_data['id'], new_files)
                    conn.commit()
                    if n:
                        st.toast(i18n.t("items.photos_added", n=n), icon="🖼️")
                    else:
                        st.warning(i18n.t("items.photos_none_new"))
                    st.rerun()
                except Exception as e:
                    db.logger.exception("添加物品图片失败")
                    st.error(i18n.t("items.photo_add_fail", err=e))
                    conn.rollback()

    img_rows = repo.load_images_full(conn, item_data['id'])
    if img_rows:
        st.write(i18n.t("items.existing_images"))
        for idx, (img_id, abs_path, _order) in enumerate(img_rows):
            col_img, col_up, col_down, col_del = st.columns([3, 1, 1, 1])
            with col_img:
                if os.path.exists(abs_path):
                    safe_image(abs_path, width=120)
                else:
                    st.caption(i18n.t("items.image_missing"))
            with col_up:
                if idx > 0:
                    if st.button(i18n.t("items.img_up"), key=f"img_up_{img_id}", use_container_width=True):
                        repo.move_image(conn, item_data['id'], img_id, "up")
                        st.rerun()
                else:
                    st.button(i18n.t("items.img_up"), key=f"img_up_{img_id}_disabled", disabled=True,
                              use_container_width=True)
            with col_down:
                if idx < len(img_rows) - 1:
                    if st.button(i18n.t("items.img_down"), key=f"img_down_{img_id}", use_container_width=True):
                        repo.move_image(conn, item_data['id'], img_id, "down")
                        st.rerun()
                else:
                    st.button(i18n.t("items.img_down"), key=f"img_down_{img_id}_disabled", disabled=True,
                              use_container_width=True)
            with col_del:
                if st.button(i18n.t("items.img_del"), key=f"img_del_{img_id}", use_container_width=True):
                    repo.delete_image(conn, item_data['id'], img_id)
                    st.rerun()
    else:
        st.caption(i18n.t("common.no_images"))


# ==================== 详情页 ====================

def render_detail_page(conn, item, container_options):
    # 进入详情页默认置顶（点 3）：尤其从容器/树详情底部点进来时，窗口仍停在原列表底部，
    # 不置顶会导致详情页也停在底部，观感异常。物品列表本身用内部 .dvn-scroller（非窗口滚动），
    # 此 window 滚动置顶不影响列表滚动记忆。
    # height=0 但元素容器实测占 26px+gap，把详情内容顶下来（probe20 item_detail）；
    # 包 key 容器交 CSS 整体隐藏（.st-key-detail_top_iframe），JS 照常执行
    with st.container(key="detail_top_iframe"):
        st.components.v1.html("<script>(function(){window.scrollTo(0,0);})();</script>", height=0)
    container_name = next((n for n, cid in container_options.items() if cid == item['container_id']),
                          i18n.t("items.unfiled"))

    col1, col2, col3, col4 = st.columns([1, 6, 1, 1])
    with col1:
        if st.button(i18n.t("items.back"), use_container_width=True):
            st.session_state.detail_item_id = None
            _restore_nav_origin()   # A1：回到原页面/原位置（而非物品列表顶层）
            st.rerun()
    with col3:
        if st.button(i18n.t("items.edit"), use_container_width=True):
            start_edit(conn, item['id'], container_options)
            st.rerun()
    with col4:
        if st.button(i18n.t("items.delete"), use_container_width=True):
            confirm_delete(conn, item['id'], item['name'])

    st.subheader(i18n.t("items.detail_title", item_no=item['item_no'], name=item['name']))

    img_rows = repo.load_images_full(conn, item['id'])
    if img_rows:
        st.write(i18n.t("items.detail_images"))
        # 共用关系由 item_images 实时推导：某张图同时被别的物品引用时，在图区下方
        # 标注共用的物品（点按钮直接在详情间跳转）。共用提示不混入 HTML 画廊。
        peers = repo.load_image_peers(conn, item['id'])
        single = len(img_rows) == 1
        # 画廊：单张居中大图；多张用 flex 左对齐紧凑排布（不用 st.columns 等宽
        # 网格——列会占满整行把图距拉开、图又在列内居中），超宽自动折行
        gallery, fallback = [], []
        for img_id, path, _order in img_rows:
            if not os.path.exists(path):
                gallery.append('<span style="color:#888;font-size:0.85em;padding:6px 0">'
                               + i18n.t("items.image_missing") + '</span>')
                continue
            url = _media_original_url(path, f"detail_img_{img_id}")
            if url:
                gallery.append(f'<img src="{url}" alt="" style="{_detail_img_style(single)}">')
            else:
                fallback.append(path)  # 取原图 URL 失败（异常/无运行时）→ st.image 兜底
        if gallery:
            if single:
                st.markdown("<div style='text-align:center'>" + "".join(gallery) + "</div>",
                            unsafe_allow_html=True)
            else:
                st.markdown(
                    '<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-start">'
                    + "".join(gallery) + "</div>",
                    unsafe_allow_html=True)
        for path in fallback:
            safe_image(path, use_container_width=True)
        # 共用物品提示（集中列于图区下方，按图顺序编号保持归属）
        for idx, (img_id, _path, _order) in enumerate(img_rows):
            shared = peers.get(img_id)
            if shared:
                st.caption(i18n.t("items.img_shared_at", n=idx + 1))
                bcols = st.columns(len(shared))
                for j, (pid, pno, pname) in enumerate(shared):
                    with bcols[j]:
                        if st.button(pno, key=f"imgpeer_{pid}_{img_id}",
                                     help=pname, use_container_width=True):
                            st.session_state.container_detail_id = None
                            st.session_state.tree_detail_id = None
                            st.session_state.detail_item_id = pid
                            st.rerun()
    else:
        st.caption(i18n.t("common.no_images"))

    st.divider()

    # --- 关联物品（手动录入的关系，点击按钮直接跳到对方详情）---
    related = repo.load_related_items(conn, item['id'])
    st.write(i18n.t("items.related_title"))
    if related:
        for k in range(0, len(related), 3):
            row_cols = st.columns(min(3, len(related) - k))
            for j, (rid, rno, rname) in enumerate(related[k:k + 3]):
                with row_cols[j]:
                    if st.button(f"{rno} {rname}", key=f"related_{rid}",
                                 use_container_width=True):
                        st.session_state.container_detail_id = None
                        st.session_state.tree_detail_id = None
                        st.session_state.detail_item_id = rid
                        st.rerun()
    else:
        st.caption(i18n.t("items.related_empty"))

    st.divider()
    col1, col2 = st.columns(2)
    with col1:
        st.write(f"{i18n.t('items.f_item_no')}: {item['item_no']}")
        st.write(f"{i18n.t('items.f_name')}: {item['name']}")
        st.write(f"{i18n.t('items.f_container')}: {container_name}")
        st.write(f"{i18n.t('items.f_purchase_date')}: {item['purchase_date'] or i18n.t('items.not_set')}")
    with col2:
        st.write(f"{i18n.t('items.f_platform')}: {item['platform']}")
        st.write(f"{i18n.t('items.f_order_no')}: {item['order_no']}")
        price_text = f"¥{item['price']:.2f}" if item['price'] else i18n.t("items.not_set")
        st.write(f"{i18n.t('items.f_price')}: {price_text}")
        qty = item.get('quantity') or 1
        unit_text = (item.get('unit') or '').strip()
        st.write(f"{i18n.t('items.f_quantity')}: {qty}{(' ' + unit_text) if unit_text else ''}")
        if item['price']:
            st.write(f"{i18n.t('items.f_subtotal')}: ¥{item['price'] * qty:.2f}")
        st.write(f"{i18n.t('items.f_tags')}: {item['tags']}")
    if item['features']:
        st.write(f"{i18n.t('items.f_features')}: {item['features']}")
    if item['description']:
        st.write(f"{i18n.t('items.f_description')}: {item['description']}")


# ==================== 列表视图 ====================

def render_list_view(conn, df_all, total_items, container_options):
    df_display = df_all[['id', 'item_no', 'name', 'container_name', 'purchase_date', 'platform',
                        'price', 'quantity', 'tags']].copy()
    # 小计 = 单价 × 数量（数值先算，再格式化；数量缺省按 1）
    df_display['subtotal'] = (df_display['price'].fillna(0) * df_display['quantity'].fillna(1))
    # NaN（库中 NULL 价格读入 pandas）与 0（表单默认值=未设置）都显示空串，
    # 仅真实价格格式化（if x 会把 0.0 判空，但 NaN 是 truthy 会漏成 ¥nan）
    df_display['price'] = df_display['price'].apply(
        lambda x: f"¥{x:.2f}" if pd.notna(x) and x else "")
    df_display['subtotal'] = df_display['subtotal'].apply(lambda x: f"¥{x:.2f}" if x else "")

    # --- 表格（Step 2：包一层带 key 容器供 CSS/JS 定位）---
    # 限高 300 紧凑网格（滚动容器是内部 .dvn-scroller，由下方 JS 捕获/还原 scrollTop）。
    # 表格先渲染，下方工具栏直接读 event.selection.rows 即本轮最新选中，
    # 不存在"选中结果滞后一帧"的问题；同时写回 session_state 供批量删除后清空。
    with st.container(key="item_list_wrap"):
        event = st.dataframe(
            df_display,
            key="item_table",
            selection_mode="multi-row",
            on_select="rerun",
            use_container_width=True,
            height=300,
            hide_index=True,
            column_config={
                "id": None,
                "item_no": i18n.t("form.item_no"),
                "name": i18n.t("form.name"),
                "container_name": i18n.t("form.container"),
                "purchase_date": i18n.t("form.purchase_date"),
                "platform": i18n.t("form.platform"),
                "price": i18n.t("form.price"),
                "quantity": i18n.t("form.quantity"),
                "subtotal": i18n.t("items.subtotal"),
                "tags": i18n.t("form.tags")
            }
        )
    # 当前轮选中：过滤越界旧索引（删除/筛选后行号可能失效）
    selected_indices = [i for i in event.selection.rows if 0 <= i < len(df_all)]
    selected_item_ids = df_all.iloc[selected_indices]['id'].tolist()
    selected_count = len(selected_item_ids)
    st.session_state.selected_indices = list(event.selection.rows)

    # --- 选中提示（放表格与吸底工具栏之间，避免被固定栏顶出视线）---
    # Step 2.5：包 key 容器供 CSS 紧凑化（小字号/小内边距 + 上下对称负边距，贴紧吸底工具栏）
    with st.container(key="list_hint"):
        if total_items > 0 and selected_count == 0:
            st.info(i18n.t("items.hint_no_selection"))
        elif selected_count == 1:
            st.success(i18n.t("items.hint_one"))
        elif selected_count > 1:
            st.success(i18n.t("items.hint_many", n=selected_count))

    # --- 工具栏（fixed 钉死视口底部：不依赖页面滚动，见 app.py 全局样式）---
    # 未选中时按钮 disabled（与容器列表一致）：详情/编辑需恰好选中 1 行，
    # 删除/导出需至少 1 行。选中后 on_select="rerun" 会立即刷新按钮状态。
    with st.container(key="list_toolbar"):
        col_tool1, col_tool2, col_tool3, col_tool4, col_tool5 = st.columns([3, 3, 3, 3, 5])
        with col_tool1:
            if selected_count == 1:
                if st.button(i18n.t("items.view_detail"), key="item_detail_active",
                             use_container_width=True):
                    # 互斥：清掉其它 Tab 的详情态，避免残留的容器/树详情劫持活动 Tab
                    st.session_state.container_detail_id = None
                    st.session_state.tree_detail_id = None
                    st.session_state.detail_item_id = selected_item_ids[0]
                    st.session_state.nav_origin = {
                        "source": "items", "item_id": selected_item_ids[0],
                        "view": st.session_state.view_mode,
                        "card_page": st.session_state.get("card_page", 1)}
                    st.rerun()
            else:
                st.button(i18n.t("items.view_detail"), key="item_detail_disabled",
                          disabled=True, use_container_width=True)
        with col_tool2:
            if selected_count == 1:
                if st.button(i18n.t("items.edit"), key="item_edit_active",
                             use_container_width=True):
                    start_edit(conn, selected_item_ids[0], container_options)
                    st.session_state.nav_origin = {
                        "source": "items", "item_id": selected_item_ids[0],
                        "view": st.session_state.view_mode,
                        "card_page": st.session_state.get("card_page", 1)}
                    st.rerun()
            else:
                st.button(i18n.t("items.edit"), key="item_edit_disabled",
                          disabled=True, use_container_width=True)
        with col_tool3:
            if selected_count > 0:
                if st.button(i18n.t("items.delete"), key="item_delete_active",
                             use_container_width=True):
                    batch_delete_dialog(conn, selected_item_ids)
            else:
                st.button(i18n.t("items.delete"), key="item_delete_disabled",
                          disabled=True, use_container_width=True)
        with col_tool4:
            if selected_count > 0:
                if st.button(i18n.t("items.export_selected"), key="item_export_active",
                             use_container_width=True):
                    export_df = df_all[df_all['id'].isin(selected_item_ids)]
                    csv = export_df.to_csv(index=False).encode('utf-8-sig')
                    b64 = base64.b64encode(csv).decode()
                    href = f'<a href="data:file/csv;base64,{b64}" download="export_selected.csv">{i18n.t("items.click_download")}</a>'
                    st.markdown(href, unsafe_allow_html=True)
                    st.success(i18n.t("items.export_ok"))
            else:
                st.button(i18n.t("items.export_selected"), key="item_export_disabled",
                          disabled=True, use_container_width=True)
        with col_tool5:
            st.caption(i18n.t("items.list_count", total=total_items, n=selected_count))

    # 列表滚动位置还原（A1 位置还原）：st.dataframe 真实滚动容器是内部
    # `.dvn-scroller`（glide 虚拟滚动）；本脚本跑在 components iframe 里，必须
    # window.parent.document 才能摸到主页面 DOM。
    # v3（点 4 + 用户反馈"返回时顶/底交替闪、最后停在顶"）：旧版在 0~4000ms 长窗里
    # 反复设 scrollTop，与 glide 的初始化(0)互相抢位 → 闪烁且最终被框架覆盖停在顶。
    # v3 改为「发现新 scroller 即短窗(~700ms)强制还原 + 一旦用户自己滚动立即释放」，
    # 既压过 glide 初始化的抖动，又不长时间霸占滚动（避免进入详情/返回时弹回顶部）。
    # 短窗过后用户自由滚动；若期间发生 rerun 重挂载，tick 会再检出新元素并重新短窗还原。
    # 监听仅当滚动元素正是已还原元素时才写回存储，避免未还原前把 0 存进去。
    # 切 Tab 时由 app.py 统一清 localStorage（点 6），故切回本 Tab 回到顶部而非残留旧位置。
    # 浏览器实测见 tests/browser_test.py。
    _js = (
        "<script>(function(){"
        "var doc=window.parent.document,KEY='wh_items_list_scroll',last=null;"
        # 限定物品列表容器：st.tabs 各 Tab 都可能渲染 dataframe，全局第一个未必是本列表
        "function scroller(){var df=doc.querySelector('.st-key-item_list_wrap [data-testid=\"stDataFrame\"]');"
        "return df?df.querySelector('.dvn-scroller'):null;}"
        "function save(){if(this===last){try{localStorage.setItem(KEY,this.scrollTop);}catch(e){}}}"
        # 短窗强制 + 用户滚动即释放（与 app.py 的 whEnforce 同思路）
        "function enforce(g,val,ms){var t0=Date.now(),stopped=false,el=g,win=window.parent;"
        "function set(){el.scrollTop=val;}"
        "function release(){stopped=true;}"
        "if(!window.__whRelSet){window.__whRelSet=new Set();"
        "function fire(e){var t=e.target;if(e.type==='keydown'&&t&&(t.tagName==='INPUT'||t.tagName==='TEXTAREA'||t.isContentEditable))return;window.__whRelSet.forEach(function(fn){fn();});}"
        "win.addEventListener('wheel',fire,{passive:true,capture:true});"
        "win.addEventListener('touchmove',fire,{passive:true,capture:true});"
        "win.addEventListener('keydown',fire,{capture:true});}"
        "window.__whRelSet.add(release);"
        "function onScroll(){if(Math.abs(el.scrollTop-val)>2)stopped=true;}"
        "el.addEventListener('scroll',onScroll,{passive:true});"
        "function loop(){if(stopped){window.__whRelSet.delete(release);return;}set();if(Date.now()-t0<ms)requestAnimationFrame(loop);else window.__whRelSet.delete(release);}loop();}"
        "function tick(){var g=scroller();if(!g)return;"
        "if(!g.__whBound){g.__whBound=1;g.addEventListener('scroll',save,{passive:true});}"
        "if(g!==last){last=g;var y=parseInt(localStorage.getItem(KEY)||'0',10);enforce(g,y,700);}}"
        # 网格为异步挂载且随 rerun 重挂载：每个新 iframe 脚本都对当前元素做绑定/还原
        "[0,120,300,600,1000,1600,2400,4000].forEach(function(t){setTimeout(tick,t);});"
        "})();</script>"   # 注意：此串非 f-string，双写大括号会原样输出成 JS 语法错误
    )
    st.components.v1.html(_js, height=0)


# ==================== 卡片视图 ====================

def render_card_view(conn, df_all, total_items):
    # 每页数量：卡片是 4 列网格，档位取 4 的倍数（翻倍梯）→ 每页都是整行，
    # 不会出现半行孤卡；默认 96（24 行），库大时少翻页。
    # key 必填：st.tabs 每轮渲染全部 Tab，物品/容器两个卡片视图的 selectbox
    # 参数完全相同，无 key 时自动 ID 撞 DuplicateWidgetID（两 Tab 同为卡片视图即崩）
    page_size = st.selectbox(i18n.t("items.page_size"), [48, 96, 192, 384], index=1,
                             key="items_page_size")
    total_pages = max(1, (total_items + page_size - 1) // page_size)
    if 'card_page' not in st.session_state:
        st.session_state.card_page = 1
    # 筛选/删除后数据量变化，旧页码可能越界 → clamp 到合法范围（否则 number_input 抛 ValueError）
    st.session_state.card_page = min(max(1, st.session_state.card_page), total_pages)

    col1, col2, col3 = st.columns([2, 2, 4])
    with col1:
        st.write(i18n.t("items.card_count", total=total_items))
    with col2:
        if total_pages > 1:
            st.session_state.card_page = st.number_input(i18n.t("items.page_no"), min_value=1,
                                                         max_value=total_pages,
                                                         value=st.session_state.card_page, step=1,
                                                         key="items_page_no")

    start = (st.session_state.card_page - 1) * page_size
    end = start + page_size
    df_page = df_all.iloc[start:end]

    if df_page.empty:
        st.info(i18n.t("common.no_items"))
    else:
        # 批量取首图，消除逐卡 N+1 查询
        first_imgs = repo.load_first_image_map(conn, df_page['id'].tolist())
        cols = st.columns(4)
        for idx, row in df_page.iterrows():
            with cols[idx % 4]:
                # 每卡锚点：返回卡片视图时 scrollIntoView 精确还原到原卡位置
                st.markdown(f'<a id="card-item-{int(row["id"])}"></a>', unsafe_allow_html=True)
                img = first_imgs.get(row['id'])
                if img and os.path.exists(img):
                    # 卡片首图与详情页缩略图同规格：HTML img + CSS 限高，走 media
                    # 原图 URL（st.image 满列宽会把竖图撑得过高，且服务端重编码）
                    url = _media_original_url(img, f"card_img_{int(row['id'])}")
                    if url:
                        st.markdown(
                            f'<img src="{url}" alt="" style="display:block;max-width:100%;'
                            f'max-height:{_DETAIL_IMG_MAX_H}px;width:auto;height:auto;'
                            f'margin:0 auto;border-radius:8px">',
                            unsafe_allow_html=True)
                    else:
                        safe_image(img, use_container_width=True)
                else:
                    # 无图卡片渲染本地占位块，不请求外链 placeholder（离线/墙内破图）
                    st.markdown(_no_image_markdown(i18n.t("common.no_images")),
                                unsafe_allow_html=True)

                st.subheader(row['name'])
                st.caption(f"📌 {row['item_no']}")
                st.caption(f"📦 {row['container_name'] or i18n.t('items.unfiled')}")
                if row['tags']:
                    st.caption(f"🏷️ {row['tags']}")

                if st.button(i18n.t("items.open_detail"), key=f"card_{row['id']}", use_container_width=True):
                    # 互斥：清掉其它 Tab 的详情态
                    st.session_state.container_detail_id = None
                    st.session_state.tree_detail_id = None
                    st.session_state.detail_item_id = row['id']
                    st.session_state.nav_origin = {
                        "source": "items", "item_id": row['id'], "view": "card",
                        "card_page": st.session_state.get("card_page", 1)}
                    st.rerun()

        if total_pages > 1:
            col1, col2 = st.columns([1, 5])
            with col1:
                if st.button(i18n.t("items.prev_page")):
                    if st.session_state.card_page > 1:
                        st.session_state.card_page -= 1
                        st.rerun()
            with col2:
                if st.button(i18n.t("items.next_page")):
                    if st.session_state.card_page < total_pages:
                        st.session_state.card_page += 1
                        st.rerun()

    # 卡片视图位置还原（A1 位置还原）：返回时若标记了 scroll_to_card，跳回对应页并
    # 滚到该卡锚点（card_page 已在 _restore_nav_origin 中设回原页）。
    _target = st.session_state.get("scroll_to_card")
    if _target is not None:
        st.components.v1.html(
            f"<script>(function(){{var doc=window.parent.document,"
            f"el=doc.getElementById('card-item-{int(_target)}');"
            f"if(el){{[0,80,200,400].forEach(function(t){{setTimeout(function(){{"
            f"el.scrollIntoView({{block:'center'}});}},t);}});}}}})();</script>",
            height=0)
        st.session_state.scroll_to_card = None


# ==================== Tab 入口 ====================

def render(conn, search, tag_filter, container_options, df_shared=None):
    # 会话状态：新增物品子页面开关（Phase 7：新增入口由独立 Tab 收进本 Tab）
    if 'add_item_mode' not in st.session_state:
        st.session_state.add_item_mode = False

    # 详情/编辑/新增都是子页面：优先渲染并 return，避免浏览态控件（视图切换 radio、
    # 新增入口）出现在子页面顶部。注意不能 st.stop()——那会中断整个
    # 脚本，st.tabs 全量渲染，其后所有 tab 内容都会变空。
    if st.session_state.detail_item_id is not None:
        item = repo.load_item_by_id(conn, st.session_state.detail_item_id)
        if item is None:
            st.error(i18n.t("items.not_found"))
            st.session_state.detail_item_id = None
            st.rerun()
            return
        render_detail_page(conn, item, container_options)
        return

    if st.session_state.edit_item_id is not None:
        item_data = repo.load_item_by_id(conn, st.session_state.edit_item_id)
        if not item_data:
            st.warning(i18n.t("items.edit_not_found"))
            st.session_state.edit_item_id = None
            st.rerun()
            return
        render_edit_mode(conn, item_data, container_options)
        return

    # --- 新增物品子页面（Phase 7：原独立「➕ 新增物品」Tab 收进本 Tab）---
    if st.session_state.add_item_mode:
        add_tab.render(conn, container_options)
        return

    # --- 浏览态控制行（Phase 10 Step1）---
    # 布局：[ 视图 radio | ➕ 新增物品（水平居中）| 留白]
    # - View Mode 标签已按反馈移除（只留选项）；radio 自带 label 折叠
    #   （label_visibility="collapsed"）保留可访问性，不显示文字；
    # - 「➕ 新增物品」不再贴最右侧：列比例 [5,2,5] 使按钮列中心正好落在主内容区
    #   50% 处，与吸底工具栏的中心线一致；
    # - 整行包一层带 key 的 container，供 Step 3「列表全屏」整体隐藏。
    with st.container(key="items_viewrow"):
        col_left, col_add, col_pad, col_fs = st.columns([5, 2, 3, 2])
        with col_left:
            mode_labels = [i18n.t("items.view_list"), i18n.t("items.view_card")]
            current_mode = st.session_state.view_mode if st.session_state.view_mode in ("list", "card") else "list"
            mode_choice = st.radio(i18n.t("items.switch_view"), mode_labels, horizontal=True,
                                   label_visibility="collapsed",
                                   index=0 if current_mode == "list" else 1)
            st.session_state.view_mode = "list" if mode_choice == mode_labels[0] else "card"
        with col_add:
            if st.button(i18n.t("items.add_btn"), key="items_add_btn", use_container_width=True):
                st.session_state.add_item_mode = True
                st.session_state.add_staged_photos = []   # 进入新增前清空照片暂存草稿
                st.rerun()
        # Step 3 列表全屏：仅列表视图显示（卡片视图无表格，进入全屏会空白）
        with col_fs:
            if st.session_state.view_mode == 'list':
                if st.button(i18n.t("app.fullscreen"), key="items_fullscreen_btn",
                             use_container_width=True):
                    st.session_state.list_fullscreen = True
                    st.rerun()

    # 获取数据（用传入的 tag_filter，与 sidebar 同步后的 session_state 保持一致）
    # df_shared：app.py 每 rerun 只查一次的主数据（st.tabs 全量渲染下四个 Tab 共享）
    df_all = df_shared if df_shared is not None else repo.get_filtered_data(conn, search, tag_filter)
    total_items = len(df_all)

    # 页面滚动锁定（需求：页面不能滚，只有 list 内部滚）：list 视图注入 :root 变量，
    # app.py 同步 JS 按活动 Tab + 变量给 body 加 wh-lock-scroll（stMain overflow:hidden）。
    # 变量写在 Tab 面板内——子页面 rerun 时面板不渲染，锁自动解除。
    st.markdown(
        f"<style>:root{{--wh-items-lock:{'1' if st.session_state.view_mode == 'list' else '0'}}}</style>",
        unsafe_allow_html=True)

    # --- 列表视图 ---
    if st.session_state.view_mode == "list":
        render_list_view(conn, df_all, total_items, container_options)
    # --- 卡片视图 ---
    else:
        render_card_view(conn, df_all, total_items)
