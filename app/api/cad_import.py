"""CAD 文件导入 API — 支持 DXF 解析（ezdxf）和 DWG 转换提示

PRD §7.1: DWG/DXF 文件导入
- DXF: 使用 ezdxf 库解析 LINE/LWPOLYLINE/CIRCLE/ARC/TEXT 实体，返回结构化 JSON
- DWG: 闭源二进制格式，尝试调用系统 dwg2dxf 命令（LibreDWG）转换后解析；
       未安装时返回 422 + 转换指引
"""
import asyncio
import io
import json
import logging
import os
import resource
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, status
from pydantic import BaseModel

from app.auth import get_current_user
from app.models.user import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/cad-import", tags=["CAD 导入"])

# 允许的实体类型
SUPPORTED_ENTITIES = {"LINE", "LWPOLYLINE", "CIRCLE", "ARC", "TEXT", "POINT"}

# 解析资源上限（服务端固定，客户端参数/请求头不可覆盖）。
# 上传图纸与 DWG 转换产物都按实际字节数校验；记录数按全文件 group code 0 计
# （含 BLOCKS / TABLES / OBJECTS，ezdxf 会全部加载，不只模型空间）。
MAX_DRAWING_BYTES = 512 * 1024
MAX_DRAWING_RECORDS = 4_000
PARSE_TIMEOUT_SECONDS = 2.0
MAX_CONCURRENT_PARSES = 2

_BINARY_DXF_SENTINEL = b"AutoCAD Binary DXF\r\n\x1a\x00"
_parse_slots = threading.BoundedSemaphore(MAX_CONCURRENT_PARSES)


class CADImportResult(BaseModel):
    """CAD 文件解析结果"""
    file_type: str  # dxf | dwg
    entity_count: int
    lines: list[dict]  # [{x1,y1,x2,y2}]
    polylines: list[list[dict]]  # [[{x,y},...]]
    circles: list[dict]  # [{x,y,r}]
    arcs: list[dict]  # [{x,y,r,start_angle,end_angle}]
    texts: list[dict]  # [{x,y,text,height}]
    bounds: dict | None  # {min_x, min_y, max_x, max_y}
    converted_from_dwg: bool = False  # DWG 是否已成功转换


def _reject_oversize(size: int) -> None:
    if size > MAX_DRAWING_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"图纸文件过大（上限 {MAX_DRAWING_BYTES // 1024} KB），请精简图纸或分图层导出后再上传",
        )


def _count_dxf_records(content: bytes) -> int:
    """用 ezdxf 自身的 tag 分词器统计 group code 0 记录数（不构建文档）。

    ASCII 分支与 ezdxf.readfile 一致使用通用换行；超出上限即停止计数。
    """
    from ezdxf.lldxf.tagger import ascii_tags_loader, binary_tags_loader

    if content.startswith(_BINARY_DXF_SENTINEL):
        tags = binary_tags_loader(content)
    else:
        stream = io.TextIOWrapper(io.BytesIO(content), encoding="latin-1", newline=None)
        tags = ascii_tags_loader(stream)

    records = 0
    try:
        for tag in tags:
            if tag.code == 0:
                records += 1
                if records > MAX_DRAWING_RECORDS:
                    break
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"DXF 解析失败: {e}")
    return records


def _check_drawing_limits(content: bytes) -> None:
    _reject_oversize(len(content))
    if _count_dxf_records(content) > MAX_DRAWING_RECORDS:
        raise HTTPException(
            status_code=422,
            detail=f"图纸记录数超过上限（{MAX_DRAWING_RECORDS} 条，含图块定义），请精简后再上传",
        )


def _read_child_output(fd: int, deadline: float) -> bytes:
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    chunks = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not poller.poll(remaining * 1000):
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=f"DXF 解析超时（{PARSE_TIMEOUT_SECONDS:g}s），图纸可能过于复杂",
            )
        chunk = os.read(fd, 65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _run_parser_in_child(path: str) -> CADImportResult:
    """在 fork 出的子进程中解析，超过 PARSE_TIMEOUT_SECONDS 直接 SIGKILL。

    线程无法被中止，ezdxf 解析又长时间持有 GIL，因此必须用可杀死的进程承载。
    """
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            try:
                cpu_limit = int(PARSE_TIMEOUT_SECONDS) + 1
                resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
            except (ValueError, OSError):
                pass
            try:
                message = {"ok": True, "result": _parse_dxf_file(path).model_dump()}
            except HTTPException as e:
                message = {"ok": False, "status": e.status_code, "detail": e.detail}
            except BaseException as e:
                message = {"ok": False, "status": 422, "detail": f"DXF 解析失败: {e}"}
            view = memoryview(json.dumps(message).encode("ascii"))
            while view:
                view = view[os.write(write_fd, view):]
        finally:
            os._exit(0)

    os.close(write_fd)
    try:
        output = _read_child_output(read_fd, time.monotonic() + PARSE_TIMEOUT_SECONDS)
    finally:
        os.close(read_fd)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    if not output:
        raise HTTPException(status_code=422, detail="DXF 解析失败: 解析进程异常退出")
    message = json.loads(output.decode("ascii"))
    if not message["ok"]:
        raise HTTPException(status_code=message["status"], detail=message["detail"])
    return CADImportResult(**message["result"])


def _parse_dxf_bytes(content: bytes) -> CADImportResult:
    """校验字节数与记录数后，在限时子进程中用 ezdxf 解析 DXF，返回结构化 JSON

    ezdxf 1.4.x 的 read() 期望文本流，对 BytesIO 兼容性差；
    这里写入临时文件后用 readfile()，自动识别 ASCII / 二进制 DXF。
    """
    try:
        import ezdxf  # noqa: F401
    except ImportError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"服务端未安装 ezdxf 库: {e}",
        )

    _check_drawing_limits(content)

    with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as tmp:
        tmp.write(content)
        tmp_path = tmp.name
    try:
        return _run_parser_in_child(tmp_path)
    finally:
        Path(tmp_path).unlink(missing_ok=True)


def _parse_dxf_file(path: str) -> CADImportResult:  # noqa: C901
    import ezdxf

    try:
        doc = ezdxf.readfile(path)
    except Exception as e:
        raise HTTPException(
            status_code=422,
            detail=f"DXF 解析失败: {e}",
        )

    msp = doc.modelspace()
    lines, polylines, circles, arcs, texts = [], [], [], [], []
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")

    def _update_bounds(x, y):
        nonlocal min_x, min_y, max_x, max_y
        min_x = min(min_x, x)
        min_y = min(min_y, y)
        max_x = max(max_x, x)
        max_y = max(max_y, y)

    for ent in msp:
        dxftype = ent.dxftype()
        if dxftype == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            lines.append({"x1": s.x, "y1": s.y, "x2": e.x, "y2": e.y})
            _update_bounds(s.x, s.y)
            _update_bounds(e.x, e.y)
        elif dxftype == "LWPOLYLINE":
            pts = [{"x": p[0], "y": p[1]} for p in ent.get_points()]
            if len(pts) >= 2:
                polylines.append(pts)
                for p in pts:
                    _update_bounds(p["x"], p["y"])
        elif dxftype == "CIRCLE":
            c, r = ent.dxf.center, ent.dxf.radius
            circles.append({"x": c.x, "y": c.y, "r": r})
            _update_bounds(c.x - r, c.y - r)
            _update_bounds(c.x + r, c.y + r)
        elif dxftype == "ARC":
            c, r = ent.dxf.center, ent.dxf.radius
            arcs.append({
                "x": c.x, "y": c.y, "r": r,
                "start_angle": ent.dxf.start_angle,
                "end_angle": ent.dxf.end_angle,
            })
            _update_bounds(c.x - r, c.y - r)
            _update_bounds(c.x + r, c.y + r)
        elif dxftype == "TEXT":
            p = ent.dxf.insert
            texts.append({
                "x": p.x, "y": p.y,
                "text": ent.dxf.text or "",
                "height": ent.dxf.height if hasattr(ent.dxf, "height") else 0,
            })
            _update_bounds(p.x, p.y)

    bounds = None
    if min_x != float("inf"):
        bounds = {
            "min_x": round(min_x, 4), "min_y": round(min_y, 4),
            "max_x": round(max_x, 4), "max_y": round(max_y, 4),
            "width": round(max_x - min_x, 4),
            "height": round(max_y - min_y, 4),
        }

    return CADImportResult(
        file_type="dxf",
        entity_count=len(lines) + len(polylines) + len(circles) + len(arcs) + len(texts),
        lines=lines, polylines=polylines, circles=circles, arcs=arcs, texts=texts,
        bounds=bounds,
    )


def _try_convert_dwg(content: bytes) -> bytes:
    """尝试使用系统 dwg2dxf 命令（LibreDWG）将 DWG 转换为 DXF

    返回 DXF 文件内容；转换失败抛出 HTTPException 含转换指引。
    """
    _reject_oversize(len(content))
    dwg2dxf = shutil.which("dwg2dxf")
    if not dwg2dxf:
        raise HTTPException(
            status_code=422,
            detail=(
                "DWG 为 AutoCAD 闭源二进制格式，服务端未安装转换器。请选择以下方案之一：\n"
                "1. 安装 LibreDWG：brew install libredwg（macOS）\n"
                "2. 使用 ODA File Converter（免费）：https://www.opendesign.com/guestfiles/oda_file_converter\n"
                "3. 在 AutoCAD / BricsCAD 中另存为 DXF 后再上传\n"
                "4. 直接上传 DXF 文件"
            ),
        )
    # 安全加固：仅允许系统标准路径下的 dwg2dxf
    if not any(dwg2dxf.startswith(p) for p in ("/usr/bin/", "/usr/local/bin/", "/opt/homebrew/bin/")):
        raise HTTPException(status_code=422, detail="dwg2dxf 路径不在白名单中")

    with tempfile.NamedTemporaryFile(suffix=".dwg", delete=False) as dwg_tmp:
        dwg_tmp.write(content)
        dwg_path = dwg_tmp.name
    dxf_path = dwg_path.replace(".dwg", ".dxf")

    try:
        result = subprocess.run(
            [dwg2dxf, dwg_path, "-o", dxf_path],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode != 0 or not Path(dxf_path).exists():
            raise HTTPException(
                status_code=422,
                detail=f"DWG 转换失败（dwg2dxf 退出码 {result.returncode}）: {result.stderr[:200]}",
            )
        with open(dxf_path, "rb") as f:
            dxf_content = f.read(MAX_DRAWING_BYTES + 1)
        _reject_oversize(len(dxf_content))
        return dxf_content
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="DWG 转换超时（30s），文件可能过大或损坏",
        )
    finally:
        for p in (dwg_path, dxf_path):
            try:
                Path(p).unlink(missing_ok=True)
            except Exception:
                pass


def _import_drawing(content: bytes, is_dwg: bool) -> CADImportResult:
    if not _parse_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CAD 解析任务繁忙，请稍后重试",
        )
    try:
        if not is_dwg:
            return _parse_dxf_bytes(content)
        # 尝试用 LibreDWG 转换为 DXF 后解析
        result = _parse_dxf_bytes(_try_convert_dwg(content))
        result.file_type = "dwg"
        result.converted_from_dwg = True
        return result
    finally:
        _parse_slots.release()


@router.post("/dxf", response_model=CADImportResult)
async def import_dxf_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """上传 DXF 文件，服务端用 ezdxf 解析返回结构化 JSON

    支持实体：LINE / LWPOLYLINE / CIRCLE / ARC / TEXT
    返回结果包含所有实体的几何数据 + 整体边界框
    """
    if not file.filename:
        raise HTTPException(status_code=400, detail="缺少文件名")
    name = file.filename.lower()
    if not name.endswith((".dxf", ".dwg")):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="仅支持 .dxf 或 .dwg 文件",
        )

    content = await file.read(MAX_DRAWING_BYTES + 1)
    _reject_oversize(len(content))

    # 解析在限时子进程中执行，线程仅等待结果，不阻塞 event loop
    return await asyncio.to_thread(_import_drawing, content, name.endswith(".dwg"))
