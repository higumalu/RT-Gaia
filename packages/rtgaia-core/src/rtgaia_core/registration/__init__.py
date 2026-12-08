"""影像配準引擎（GPU 加速的剛性／仿射與形變配準）。公開介面在 `engine`：

    from rtgaia_core.registration import engine
    engine.register_rigid(...)、engine.register_deformable(...)、engine.warp(...)、engine.invert(...)、
    engine.jacobian(...)、engine.landmark_tre(...)、engine.devices()

模組：`rigid`（剛性／仿射）、`demons`（diffeomorphic demons）、`bspline`（B-spline FFD）、`_metrics`（互資訊、
互相關）、`_field`（位移場運算）、`_backend`（CuPy／NumPy 切換）。病例、工作、DICOM 與用途在 `registration_*` 模組。
"""
