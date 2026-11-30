"""Общие состояния этапов. Пропускаем работу только при тех же входах И результатах."""
import hashlib
import json
import math
import os
import re
from pathlib import Path


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise ValueError(f"Повреждён файл состояния {Path(path).name}: {e.msg}") from e


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def identity(path):
    """Хеш читается кусками: гигабайтный MOV не попадает целиком в память."""
    path = Path(path)
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return {"bytes": path.stat().st_size, "sha256": h.hexdigest()}


def identities(paths):
    return {str(Path(p).resolve()): identity(p) for p in paths}


class StageCache:
    def __init__(self, path):
        self.path = Path(path)
        self.state = read_json(path, {})
        if not isinstance(self.state,dict):
            raise ValueError(f"Повреждён журнал этапов {self.path.name}: нужен объект")

    def valid(self, name, inputs, outputs, settings=None):
        record = self.state.get(name)
        if not record or not outputs or any(not Path(p).is_file() for p in outputs):
            return False
        return record == {"inputs": identities(inputs), "outputs": identities(outputs),
                          "settings": settings}

    def remember(self, name, inputs, outputs, settings=None):
        if not outputs or any(not Path(p).is_file() for p in outputs):
            raise RuntimeError(f"Этап «{name}» завершился без обязательных результатов")
        if any(not Path(p).is_file() for p in inputs):
            raise RuntimeError(f"У этапа «{name}» пропал входной файл")
        self.state[name] = {"inputs": identities(inputs), "outputs": identities(outputs),
                            "settings": settings}
        write_json(self.path, self.state)


def parse_progress(line):
    """Фактический прогресс HyperFrames; число кадров не равно общему проценту."""
    m = re.search(r"@hf-progress\s+(\{.*\})", line)
    if not m:
        return None
    try:
        row = json.loads(m.group(1))
        if "pct" not in row and row.get("code") in ("master","verify"):
            return {"pct":None,"stage":row["code"]}
        pct = float(row["pct"])
        if not math.isfinite(pct) or not 0 <= pct <= 100:
            return None
        out = {"pct": pct, "stage": str(row.get("code", "render"))[:80]}
        for key in ("done", "total"):
            value = row.get(key)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                out[key] = value
        return out
    except (ValueError, TypeError, KeyError):
        return None


class FrameMap:
    """Покусковое время old→new. Стыки, конец и округление всегда на сетке кадров."""
    def __init__(self, pieces, fps=30):
        self.fps = fps
        self.pieces = pieces
        if not isinstance(fps, int) or fps <= 0 or not pieces:
            raise ValueError("Нужна непустая покадровая карта и положительный fps")
        old_end = new_end = 0
        for row in pieces:
            a, b = row["old"]
            c, d = row["new"]
            if any(type(k) is not int for k in (a, b, c, d)) or a != old_end or c != new_end or b <= a or d <= c:
                raise ValueError("Карта времени должна быть непрерывной и целочисленной")
            old_end, new_end = b, d
        self.old_frames, self.new_frames = old_end, new_end

    @classmethod
    def from_packs(cls, old, new, fps=30):
        rows = []
        if len(old["pieces"]) != len(new["pieces"]):
            raise ValueError("Изменился отбор дублей: автоматический ретайм небезопасен")
        for a, b in zip(old["pieces"], new["pieces"]):
            if any(a[k] != b[k] for k in ("clip", "start", "end")):
                raise ValueError("Изменились исходные границы: нужен новый режиссёрский план")
            rows.append({"old": [round(a["t0"] * fps), round(a["t1"] * fps)],
                         "new": [round(b["t0"] * fps), round(b["t1"] * fps)]})
        return cls(rows, fps)

    def frame(self, k):
        if type(k) is not int or not 0 <= k <= self.old_frames:
            raise ValueError(f"Кадр {k} вне старой шкалы")
        if k == self.old_frames:
            return self.new_frames
        for row in self.pieces:
            a, b = row["old"]
            c, d = row["new"]
            if a <= k < b:
                return min(d - 1, c + round((k - a) * (d - c) / (b - a)))
        raise ValueError("Неполная карта времени")

    def window(self, a, b):
        x, y = self.frame(a), self.frame(b)
        if y <= x:
            raise ValueError("После ускорения сцена короче кадра; нужно решение режиссёра")
        return x, y


def merge_windows(windows):
    """Соседние клипы делят один круг, без однокадрового возврата к полному лицу."""
    result = []
    for a, b in sorted(windows):
        if a < 0 or b <= a:
            raise ValueError("Некорректное окно сцены")
        if result and a <= result[-1][1]:
            result[-1][1] = max(result[-1][1], b)
        else:
            result.append([a, b])
    return result
