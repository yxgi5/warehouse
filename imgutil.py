"""图片预览兜底工具。

部分格式 PIL 不支持解码（本环境 Pillow 10.4 无 avif 插件，heic 同理），
st.image 按路径或 UploadedFile 渲染时都会抛异常。此处捕获后按输入类型兜底：
- 类 file_uploader 对象（有 getvalue）：avif/webp 等浏览器可原生渲染，用
  data URI 直出原字节（暂存区预览可见真图）；heic 浏览器普遍不支持 → 占位。
- 路径/其它：退回文件名占位。
任何兜底路径自身都不允许再抛（历史上 UploadedFile 走 os.path.basename
直接 TypeError，整页崩溃——用户实测 093532032025d5cc.png.avif）。
"""
import base64
import os

import streamlit as st

# 浏览器 <img> 可原生解码的格式（heic 仅 Safari，普遍场景当不支持处理）
_BROWSER_RENDERABLE = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'avif'}
# data URI 直出的体积上限：预览是 120px 缩略图，超大文件不值得整段 base64
_DATA_URI_MAX_BYTES = 8 * 1024 * 1024


def _display_name(path):
    """兼容三类输入取展示名：路径 str / file-like（有 name）/ bytes。"""
    name = getattr(path, 'name', None)
    if not name and isinstance(path, str):
        name = path
    return os.path.basename(name) if name else '图片'


def safe_image(path, **kwargs):
    """等价于 st.image(path, **kwargs)，但渲染失败时退回占位而非抛错。

    path 可为路径、bytes 或 UploadedFile（st.file_uploader 返回值）。
    """
    try:
        st.image(path, **kwargs)
        return
    except Exception:  # noqa: BLE001 - 渲染兜底：PIL 不支持的格式/损坏文件均不致命
        pass
    # 输入含原字节（UploadedFile / BytesIO）且格式浏览器可渲染 → data URI 直出
    getvalue = getattr(path, 'getvalue', None)
    if getvalue is not None:
        try:
            from db import _detect_image_ext   # 惰性导入避免加重 db 依赖
            data = bytes(getvalue())
            ext = _detect_image_ext(data)
            if ext in _BROWSER_RENDERABLE and len(data) <= _DATA_URI_MAX_BYTES:
                mime = 'image/jpeg' if ext == 'jpg' else f'image/{ext}'
                b64 = base64.b64encode(data).decode()
                w = kwargs.get('width')
                w_attr = f' width="{int(w)}"' if isinstance(w, (int, float)) else ''
                st.markdown(f'<img src="data:{mime};base64,{b64}"{w_attr} '
                            f'style="border-radius:6px">', unsafe_allow_html=True)
                return
        except Exception:  # noqa: BLE001 - 兜底绝不再抛
            pass
    st.caption(_display_name(path))
