"""病例裡的配準：存起來的（自動配準接受後，`Case.transforms` 裡 `registration: true` 的那些）＋ 匯入的 DIR
（`Dataset.deformable_registrations`）→ 同一份清單、同一個 `Registration`（`registration_map`）。

* 存的配準：transform 的 spec（小 JSON，跟病例一起進 DB）＋ 位移場（`RTGAIA_DATA_DIR/registrations/<ref>/`：
  `dvf.npy`（float32 (z, y, x, 3) mm）、`grid.json`）。worker 與 API 要共用資料目錄（同劑量計算）。
* 匯入的 DIR：id `dicom:<SOP>:<n>`，位移場用到時才從 DICOM 檔讀（快取最近幾個）。
"""

from __future__ import annotations

import json
import shutil
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid

from .blobs import blob_root
from .registration_map import Registration

CACHE_SIZE = 4
_cache: OrderedDict[str, tuple[np.ndarray, Grid, dict[str, Any]]] = OrderedDict()
"""key → (位移場, 網格, 共用快取（反變換）)。"""
_lock = threading.Lock()


class RegistrationNotFound(KeyError):
    pass


def root() -> Path:
    return blob_root().parent / "registrations"


def artifact_dir(ref: str) -> Path:
    if not ref or "/" in ref or ref.startswith("."):
        raise ValueError(f"bad registration reference {ref!r}")
    return root() / ref


def save_artifact(ref: str, dvf: np.ndarray, grid: Grid) -> Path:
    d = artifact_dir(ref)
    d.mkdir(parents=True, exist_ok=True)
    np.save(d / "dvf.npy", np.ascontiguousarray(dvf, dtype=np.float32))
    (d / "grid.json").write_text(json.dumps(grid.to_wire()), encoding="utf-8")
    return d


def copy_artifact(src_dir: Path, ref: str) -> Path:
    """工作的結果（`…/out/dvf.npy`、`dvf_grid.json`）→ 配準的位移場目錄（工作目錄之後可以清掉）。"""
    d = artifact_dir(ref)
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src_dir / "dvf.npy", d / "dvf.npy")
    shutil.copyfile(src_dir / "dvf_grid.json", d / "grid.json")
    return d


def delete_artifact(ref: str) -> None:
    with _lock:
        _cache.pop(f"ref:{ref}", None)
    shutil.rmtree(artifact_dir(ref), ignore_errors=True)


def _cached(key: str, load: Any) -> tuple[np.ndarray, Grid, dict[str, Any]]:
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            _cache.move_to_end(key)
            return hit
    dvf, grid = load()
    value = (dvf, grid, {})
    with _lock:
        _cache[key] = value
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return value


def load_artifact(ref: str) -> tuple[np.ndarray, Grid, dict[str, Any]]:
    d = artifact_dir(ref)

    def load() -> tuple[np.ndarray, Grid]:
        if not (d / "dvf.npy").is_file():
            raise FileNotFoundError(str(d))
        return np.load(d / "dvf.npy"), Grid.from_wire(json.loads((d / "grid.json").read_text(encoding="utf-8")))

    return _cached(f"ref:{ref}", load)


def _dicom_field(entry: dict[str, Any]) -> tuple[np.ndarray, Grid, dict[str, Any]] | None:
    from .registration_dicom import read_deformable_registration

    path = str(entry["path"])

    def load() -> tuple[np.ndarray, Grid]:
        items = read_deformable_registration(path)
        it = next(x for x in items if x.moving_frame_of_reference_uid == entry["moving_frame_of_reference_uid"])
        if it.dvf is None or it.grid is None:
            raise LookupError("no deformation grid")
        return it.dvf, it.grid

    try:
        return _cached(f"dicom:{path}:{entry['moving_frame_of_reference_uid']}", load)
    except LookupError:
        return None


# ── 清單 ──────────────────────────────────────────────────────────────────────


def is_registration(spec: dict[str, Any]) -> bool:
    return bool(spec.get("registration"))


def stored(session: Any) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in session.transforms.items() if is_registration(v)}


def _image_for(session: Any, for_uid: str, prefer: str | None = None) -> Any:
    images = [s for s in session.dataset.image_series if s.frame_of_reference_uid == for_uid]
    return next((s for s in images if s.series_id == prefer), None) or next(iter(images), None)


def _label(series: Any) -> str:
    if series is None:
        return ""
    date = str((series.meta or {}).get("series_date") or "")
    d = f"{date[:4]}-{date[4:6]}-{date[6:8]}" if len(date) >= 8 else ""
    return " ".join(x for x in (str(series.modality), d) if x)


def _rigid_summary(m: np.ndarray) -> dict[str, Any]:
    c = (float(np.trace(m[:3, :3])) - 1.0) / 2.0
    return {"translation_mm": [round(float(v), 2) for v in m[:3, 3]],
            "rotation_deg": round(float(np.degrees(np.arccos(np.clip(c, -1.0, 1.0)))), 2)}  # fmt: skip


def entries(session: Any) -> list[dict[str, Any]]:
    """API 的清單：存的（新的在前）＋ 匯入的 DIR。"""
    out: list[dict[str, Any]] = []
    for reg_id, spec in sorted(stored(session).items(), key=lambda kv: str(kv[1].get("created_at") or ""),
                               reverse=True):  # fmt: skip
        fixed = _image_for(session, str(spec.get("fixed_frame_of_reference_uid")), spec.get("fixed_series_id"))
        moving = _image_for(session, str(spec.get("moving_frame_of_reference_uid")), spec.get("moving_series_id"))
        m = np.asarray(spec["matrix"], dtype=np.float64).reshape(4, 4)
        out.append({
            "registration_id": reg_id, "kind": spec.get("kind"), "source": spec.get("source") or "auto",
            "method": spec.get("method"), "label": spec.get("label") or "",
            "fixed_series_id": fixed.series_id if fixed else None,
            "moving_series_id": moving.series_id if moving else None,
            "fixed_frame_of_reference_uid": spec.get("fixed_frame_of_reference_uid"),
            "moving_frame_of_reference_uid": spec.get("moving_frame_of_reference_uid"),
            "fixed_label": _label(fixed), "moving_label": _label(moving),
            "created_by": spec.get("created_by"), "created_at": spec.get("created_at"), "job_id": spec.get("job_id"),
            "metrics": spec.get("metrics") or {}, "grid": spec.get("grid"),
            # 存入資料庫的那一份（劑量存成 RTDOSE 時參照它）；還沒存 ＝ None
            "sop_instance_uid": (spec.get("dicom") or {}).get("sop_instance_uid"),
            **_rigid_summary(m),
        })  # fmt: skip
    for e in session.dataset.deformable_registrations:
        fixed = _image_for(session, str(e["fixed_frame_of_reference_uid"]))
        moving = _image_for(session, str(e["moving_frame_of_reference_uid"]))
        out.append({
            "registration_id": e["reg_id"], "kind": "deformable", "source": "dicom", "method": None,
            "label": e.get("label") or "", "fixed_series_id": fixed.series_id if fixed else None,
            "moving_series_id": moving.series_id if moving else None,
            "fixed_frame_of_reference_uid": e["fixed_frame_of_reference_uid"],
            "moving_frame_of_reference_uid": e["moving_frame_of_reference_uid"],
            "fixed_label": _label(fixed), "moving_label": _label(moving), "created_by": None,
            "created_at": e.get("series_date"), "job_id": None, "metrics": {}, "grid": None,
            "sop_instance_uid": e.get("sop_instance_uid"),
        })  # fmt: skip
    return out


def resolve(session: Any, reg_id: str, *, with_field: bool = True) -> Registration:
    """id → `Registration`（位移場讀進來）；沒有這個配準 → `RegistrationNotFound`。"""
    spec = session.transforms.get(reg_id)
    if spec is not None and is_registration(spec):
        dvf, grid, shared = None, None, None
        if with_field and spec.get("dvf_ref"):
            dvf, grid, shared = load_artifact(str(spec["dvf_ref"]))
        return Registration(
            registration_id=reg_id, fixed_frame_of_reference_uid=str(spec["fixed_frame_of_reference_uid"]),
            moving_frame_of_reference_uid=str(spec["moving_frame_of_reference_uid"]),
            matrix=np.asarray(spec["matrix"], dtype=np.float64).reshape(4, 4), dvf=dvf, grid=grid, shared=shared,
            meta={"source": spec.get("source") or "auto", "kind": spec.get("kind"), "label": spec.get("label") or "",
                  "fixed_series_id": spec.get("fixed_series_id"), "moving_series_id": spec.get("moving_series_id"),
                  "sop_instance_uid": (spec.get("dicom") or {}).get("sop_instance_uid"), "method": spec.get("method")},
        )  # fmt: skip
    e = next((x for x in session.dataset.deformable_registrations if x["reg_id"] == reg_id), None)
    if e is None:
        raise RegistrationNotFound(reg_id)
    from .registration_dicom import read_deformable_registration

    items = read_deformable_registration(e["path"], with_vectors=False)
    it = next((x for x in items if x.moving_frame_of_reference_uid == e["moving_frame_of_reference_uid"]), None)
    if it is None:
        raise RegistrationNotFound(reg_id)
    field = _dicom_field(e) if with_field else None
    return Registration(
        registration_id=reg_id, fixed_frame_of_reference_uid=it.fixed_frame_of_reference_uid,
        moving_frame_of_reference_uid=it.moving_frame_of_reference_uid, matrix=it.matrix,
        dvf=field[0] if field else None, grid=field[1] if field else None, shared=field[2] if field else None,
        meta={"source": "dicom", "kind": "deformable", "label": e.get("label") or "",
              "sop_instance_uid": e.get("sop_instance_uid"), "method": None,
              "fixed_series_id": None, "moving_series_id": None},
    )  # fmt: skip
