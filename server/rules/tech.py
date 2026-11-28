"""科技感知：哪些配方已解锁、要解锁某个配方还差哪些科技、按已解锁科技挑最好的建筑档位。

数据来自 Mod 的 export_prototypes(kind="technologies") 与 export_prototypes(kind="recipes")（每个配方带 e=是否已解锁）。
离线（没有游戏）时用 TechState.everything()，视为全部解锁。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from server.rules.gamedata import GameData, lua_list


class Tech(BaseModel):
    name: str
    researched: bool = False
    prereqs: list[str] = Field(default_factory=list)
    unlocks: list[str] = Field(default_factory=list)
    count: float = 0.0                          # 研究单位数
    ingredients: dict[str, float] = Field(default_factory=dict)   # 每单位科技包
    seconds: float = 0.0                        # 每单位研究秒数
    trigger: str | None = None                  # 触发式科技（制作/开采某物后自动完成），不能排进研究队列
    trigger_item: str | None = None             # craft-item 触发物品名（如 iron-plate / copper-plate / lab）
    trigger_count: int = 0                      # craft-item 触发件数
    level: int = 1

    def packs(self) -> dict[str, float]:
        return {k: v * self.count for k, v in self.ingredients.items()}


class ResearchPath(BaseModel):
    """解锁目标所需、尚未研究的科技（前置在前）。"""

    targets: list[str] = Field(default_factory=list)       # 想解锁的配方
    techs: list[str] = Field(default_factory=list)         # 研究顺序
    triggers: list[str] = Field(default_factory=list)      # 其中的触发式科技（要靠制作/开采完成）
    packs: dict[str, float] = Field(default_factory=dict)  # 合计科技包
    seconds: float = 0.0                                    # 一座研究中心（速度 1）需要的总秒数
    unknown: list[str] = Field(default_factory=list)       # 没有任何科技能解锁、也没解锁的配方

    @property
    def empty(self) -> bool:
        return not self.techs and not self.unknown


# 档位从好到差；同类建筑必须外形兼容才能互换（模板按尺寸排布）
TIERS: dict[str, list[str]] = {
    "assembler": ["assembling-machine-3", "assembling-machine-2", "assembling-machine-1"],
    "furnace": ["steel-furnace", "stone-furnace"],
    "belt": ["express-transport-belt", "fast-transport-belt", "transport-belt"],
    "inserter": ["fast-inserter", "inserter"],
    "long_inserter": ["long-handed-inserter"],
    "pole": ["small-electric-pole"],
}


class TechState(BaseModel):
    techs: dict[str, Tech] = Field(default_factory=dict)
    enabled: set[str] = Field(default_factory=set)        # 已解锁配方
    known: set[str] = Field(default_factory=set)          # 游戏里存在的配方
    offline: bool = False

    @classmethod
    def everything(cls) -> TechState:
        return cls(offline=True)

    @classmethod
    def from_export(cls, techs: dict[str, dict[str, Any]], recipes: dict[str, dict[str, Any]]) -> TechState:
        st = cls()
        for name, t in techs.items():
            ing = {str(n): float(a) for n, a in lua_list(t.get("i"))}
            st.techs[name] = Tech(name=name, researched=bool(t.get("r")), prereqs=[str(x) for x in lua_list(t.get("p"))],
                                  unlocks=[str(x) for x in lua_list(t.get("u"))], count=float(t.get("n") or 0),
                                  ingredients=ing, seconds=float(t.get("s") or 0), trigger=t.get("tr"),
                                  trigger_item=t.get("ti"), trigger_count=int(t.get("tc") or 0),
                                  level=int(t.get("lv") or 1))
        for name, r in recipes.items():
            st.known.add(name)
            if r.get("e"):
                st.enabled.add(name)
        return st

    # ---- 查询 ----

    def recipe_enabled(self, recipe: str) -> bool:
        if self.offline:
            return True
        return recipe in self.enabled

    def researched(self, tech: str) -> bool:
        return self.offline or (tech in self.techs and self.techs[tech].researched)

    def unlocking_tech(self, recipe: str) -> str | None:
        """能解锁该配方的科技里，未研究前置最少的那个。"""
        cands = [t for t in self.techs.values() if recipe in t.unlocks]
        if not cands:
            return None
        return min(cands, key=lambda t: (len(self._closure([t.name])), t.name)).name

    def _closure(self, roots: list[str]) -> list[str]:
        """roots 及其所有未研究前置，按前置在前排序（深度优先后序，确定性）。"""
        order: list[str] = []
        seen: set[str] = set()

        def visit(n: str) -> None:
            if n in seen:
                return
            seen.add(n)
            t = self.techs.get(n)
            if t is None or t.researched:
                return
            for p in sorted(t.prereqs):
                visit(p)
            order.append(n)

        for r in roots:
            visit(r)
        return order

    def path_for_recipes(self, recipes: list[str]) -> ResearchPath:
        out = ResearchPath(targets=sorted(set(recipes)))
        roots: list[str] = []
        for r in out.targets:
            if self.recipe_enabled(r):
                continue
            t = self.unlocking_tech(r)
            if t is None:
                out.unknown.append(r)
            else:
                roots.append(t)
        out.techs = self._closure(sorted(set(roots)))
        for n in out.techs:
            t = self.techs[n]
            if t.trigger:
                out.triggers.append(n)
                continue
            for k, v in t.packs().items():
                out.packs[k] = out.packs.get(k, 0.0) + v
            out.seconds += t.count * t.seconds
        return out

    def path_for_tech(self, tech: str) -> ResearchPath:
        out = ResearchPath(targets=[tech])
        out.techs = self._closure([tech])
        for n in out.techs:
            t = self.techs[n]
            if t.trigger:
                out.triggers.append(n)
                continue
            for k, v in t.packs().items():
                out.packs[k] = out.packs.get(k, 0.0) + v
            out.seconds += t.count * t.seconds
        return out

    # ---- 档位 ----

    def entity_enabled(self, entity: str, data: GameData) -> bool:
        """建筑能不能造：它的物品配方已解锁（离线视为可以）。传送带档位要求同档地下带和分流器也能造。"""
        if not self.recipe_enabled(entity):
            return False
        if entity in data.belts:
            return self.recipe_enabled(data.underground_for(entity)) and self.recipe_enabled(data.splitter_for(entity))
        return True

    def best(self, kind: str, data: GameData, floor: str | None = None) -> str:
        """kind 类建筑里已解锁的最好一档；全都没解锁时返回最差一档（并由规划器报出需要研究）。"""
        tiers = [t for t in TIERS[kind] if t in data.sizes or t in data.machines or t in data.belts or t in data.inserters]
        for t in tiers:
            if self.entity_enabled(t, data):
                return t
            if t == floor:
                break
        return tiers[-1]

    def upgrade_suggestions(self, data: GameData) -> list[dict[str, Any]]:
        """“升级科技”建议：每类建筑比当前最好档再高一档要研究的科技路径。

        tech 是解锁那一档的科技，first 是路径里第一个能排进研究队列的，triggers 是要靠制作/开采完成的触发式科技。"""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for kind, tiers in TIERS.items():
            cur = self.best(kind, data)
            idx = tiers.index(cur)
            if idx == 0:
                continue
            better = tiers[idx - 1]
            need = [better] + ([data.underground_for(better), data.splitter_for(better)] if better in data.belts else [])
            path = self.path_for_recipes(need)
            if not path.techs or path.unknown:
                continue
            key = path.techs[-1]                     # 真正解锁这一档的科技
            if key in seen:
                continue
            seen.add(key)
            queueable = [t for t in path.techs if t not in path.triggers]
            out.append({"kind": kind, "now": cur, "next": better, "tech": key,
                        "first": queueable[0] if queueable else None, "path": path.techs,
                        "triggers": path.triggers, "packs": {k: round(v) for k, v in path.packs.items()}})
        return out
