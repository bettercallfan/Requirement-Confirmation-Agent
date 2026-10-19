"""地图 POI 检索；保留旧工程中使用的滴滴 LBS text endpoint。

注意：API 的真实字段/权限需在你的服务端环境联调，这里没有伪造地图结果。
"""
from dataclasses import dataclass, field
from typing import Literal
import requests
from schema import PlaceCandidate


@dataclass
class PlaceSearchResult:
    status: Literal["matched", "ambiguous", "not_found", "unavailable"]
    candidates: list[PlaceCandidate] = field(default_factory=list)
    selected: PlaceCandidate | None = None
    error: str = ""


class AddressService:
    def __init__(self, api_key: str, default_city: str = "西安", candidate_limit: int = 6):
        if candidate_limit < 1:
            raise ValueError("candidate_limit 应大于 0")
        self.api_key = api_key
        self.default_city = default_city
        self.candidate_limit = candidate_limit
        self.base_url = "https://lbs.xiaojukeji.com/api/v2/place/text"

    @staticmethod
    def _normal(text: str) -> str:
        return "".join(text.split()).lower()

    def search(self, query: str, city: str | None = None) -> PlaceSearchResult:
        query = (query or "").strip()
        if not query:
            return PlaceSearchResult(status="not_found")
        try:
            response = requests.get(
                self.base_url,
                params={
                    "keywords": query, "city": city or self.default_city,
                    "key": self.api_key, "page_size": self.candidate_limit,
                },
                timeout=6,
            )
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            return PlaceSearchResult(status="unavailable", error=type(exc).__name__)

        if not isinstance(data, dict) or data.get("status") != 10000:
            return PlaceSearchResult(status="unavailable", error="地图API未返回成功状态")
        results = data.get("results")
        if not isinstance(results, list) or not results:
            return PlaceSearchResult(status="not_found")

        candidates = []
        for raw in results[:self.candidate_limit]:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                continue
            name = raw["name"].strip()
            if not name:
                continue
            poi_id = raw.get("id")
            candidates.append(PlaceCandidate(
                name=name, address=str(raw.get("address") or ""),
                poi_id=str(poi_id) if poi_id is not None else None,
                source="map",
            ))
        if not candidates:
            return PlaceSearchResult(status="not_found")

        # 简短简称（如“西交”）不自动解析，即使恰好有同名 POI，也先让用户确认。
        # 其余查询只有名称精确匹配时才自动解析；多个同名结果必须交给用户选择。
        exact = [p for p in candidates if self._normal(p.name) == self._normal(query)]
        if len(exact) == 1 and len(self._normal(query)) >= 4:
            return PlaceSearchResult(status="matched", candidates=candidates, selected=exact[0])
        return PlaceSearchResult(status="ambiguous", candidates=candidates)

    # 兼容原始项目的接口；新 Agent 使用 search()。
    def validate_address(self, address, city=None, skip_ambiguity=False):
        result = self.search(address, city)
        return {
            "valid": result.status in {"matched", "ambiguous"},
            "exact_match": result.status == "matched",
            "standard_name": result.selected.name if result.selected else "",
            "candidates": [c.model_dump() for c in result.candidates],
        }
