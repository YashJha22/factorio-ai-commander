"""L4 纯函数路由包：传送带、流体管线、地面/高架铁路与凸形无人机网纯几何求解。"""

from server.geometry.routers.belt_router import RouteError, RouteResult, route_with_retry
from server.geometry.routers.pipe_router import PipeRouteError, PipeRouter, densify
from server.geometry.routers.rail_router import (
    RailPath,
    RailRouteError,
    TileTerrain,
    place_track_signals,
    poles_along_rail,
    poles_along_rail_checked,
    route_rail,
)
from server.geometry.routers.robonet_geom import covers, linked, roboport_chain

__all__ = [
    "RouteError",
    "RouteResult",
    "route_with_retry",
    "PipeRouteError",
    "PipeRouter",
    "densify",
    "RailPath",
    "RailRouteError",
    "TileTerrain",
    "place_track_signals",
    "poles_along_rail",
    "poles_along_rail_checked",
    "route_rail",
    "covers",
    "linked",
    "roboport_chain",
]
