# -*- coding: utf-8 -*-
"""导出页的排序、筛选、分页和跨页选择，不依赖 tkinter。"""

from __future__ import annotations


class ExportView:
    page_size = 300

    def __init__(self, scores=()):
        self.scores = sorted(scores, key=lambda score: score.ticks, reverse=True)
        self.filtered = self.scores
        self.page = 0
        self.selected = set()
        # 同一身份的重复记录共用勾选状态；导出保留库中的每一条原始记录。
        self.keys = {score.key for score in self.scores}
        self.players = {score.player for score in self.scores}
        self.map_ids = {key[0] for key in self.keys}
        self.filtered_keys = self.keys
        self.duplicates = {}
        if len(self.keys) != len(self.scores):
            seen = set()
            for score in self.scores:
                key = score.key
                if key in seen:
                    self.duplicates[key] = self.duplicates.get(key, 0) + 1
                seen.add(key)

    def matches(self, scope, query, beatmaps=None):
        """只读取快照，可在线程中运行。日期按与 v4 一致的 UTC ticks 判断。"""
        query = query.strip().casefold()
        if scope == "all" and not query:
            return self.scores, self.keys
        cutoff = None
        if scope != "all":
            import datetime as dt
            from osu_db import datetime_to_ticks
            days = 30 if scope == "days30" else 7
            now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
            cutoff = datetime_to_ticks(now - dt.timedelta(days=days))
        # 库已按 ticks 降序排列。最近 N 天的结果始终是连续前缀。
        stop = len(self.scores)
        if cutoff is not None:
            low, high = 0, stop
            while low < high:
                mid = (low + high) // 2
                if self.scores[mid].ticks >= cutoff:
                    low = mid + 1
                else:
                    high = mid
            stop = low
        candidates = self.scores[:stop] if stop < len(self.scores) else self.scores
        if query:
            players = {name for name in self.players if query in name.casefold()}
            if len(players) != len(self.players):
                maps = set()
                for md5 in self.map_ids:
                    info = beatmaps.get(md5) if beatmaps is not None else None
                    if query in (info.display_name if info else md5).casefold():
                        maps.add(md5)
                candidates = [score for score in candidates
                              if score.player in players or score.beatmap_md5 in maps]
        keys = self.keys if candidates is self.scores else {score.key for score in candidates}
        return candidates, keys

    def apply_filter(self, matches, keep_page=False):
        self.filtered, self.filtered_keys = matches
        self.page = min(self.page, self.page_count - 1) if keep_page else 0

    @property
    def page_count(self):
        return max(1, (len(self.filtered) + self.page_size - 1) // self.page_size)

    def page_scores(self):
        start = self.page * self.page_size
        return self.filtered[start:start + self.page_size]

    def select_filtered(self, selected):
        if selected:
            self.selected.update(self.filtered_keys)
        else:
            self.selected.difference_update(self.filtered_keys)

    @property
    def selected_count(self):
        return len(self.selected) + sum(extra for key, extra in self.duplicates.items()
                                        if key in self.selected)

    def chosen_scores(self):
        previous = len(self.selected)
        self.selected.intersection_update(self.keys)
        scores = [score for score in self.scores if score.key in self.selected]
        return scores, previous - len(self.selected)
