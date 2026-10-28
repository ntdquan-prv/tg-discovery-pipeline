"""Turns a requested city into the area to search (copied from the service's ``pipelines/live.py``)."""

from tg_pipeline.domain.geo import BoundingBox
from tg_pipeline.pipelines.discovery import AreaError, CityRequest
from tg_pipeline.providers.opendata.nominatim import Nominatim


class LiveGeocoder:
    """Turns a requested city into the area to search: its coordinates when given, otherwise Nominatim's answer."""

    def __init__(self, nominatim: Nominatim | None, radius_km: float) -> None:
        self._nominatim = nominatim
        self._radius_km = radius_km
        self._cache: dict[str, BoundingBox] = {}  # per run; Nominatim's policy asks for results to be cached

    async def locate(self, request: CityRequest, country: str) -> BoundingBox | None:
        if request.lat is not None and request.lng is not None:
            return BoundingBox.around(request.lat, request.lng, self._radius_km)
        if self._nominatim is None:
            msg = f"{request.name}: give lat and lng, or set NOMINATIM_USER_AGENT so the city can be looked up"
            raise AreaError(msg)
        key = f"{country.upper()}|{request.name.casefold()}"
        if key not in self._cache:
            found = await self._nominatim.geocode_city(request.name, country)
            if found is None:
                return None
            self._cache[key] = BoundingBox.around(found.center_lat, found.center_lng, self._radius_km)
        return self._cache[key]
