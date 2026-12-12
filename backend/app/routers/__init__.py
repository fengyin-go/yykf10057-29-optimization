"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import isolation, resource, pipeline

# 固定路径必须排在动态的 /api/{module} 资源路由之前。
ROUTERS = [pipeline, isolation, resource]
