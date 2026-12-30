#!/usr/bin/env python3
"""Скачивает api.tl нужного слоя из официального репозитория (telegramdesktop/tdesktop).

  python3 fetch_layer.py 233              # -> api_layer233.tl
  python3 fetch_layer.py 233 -o out.tl    # свой путь
  python3 fetch_layer.py 233 --stdout     # в stdout
  python3 fetch_layer.py 233 --all        # все версии схемы этого слоя (если их было несколько коммитов)

Как работает: в конце api.tl в tdesktop стоит строка "// LAYER N". Слой растёт вместе с историей коммитов файла,
поэтому скрипт берёт список коммитов, менявших файл, и бинарным поиском находит НОВЕЙШУЮ версию файла с нужным слоем.
Только стандартная библиотека. Лимит GitHub API без токена 60 запросов/час (хватает с запасом, ~10-15 на запуск);
с токеном: export GITHUB_TOKEN=...
"""
import argparse, json, os, re, sys, urllib.error, urllib.request

REPO = "telegramdesktop/tdesktop"
PATH = "Telegram/SourceFiles/mtproto/scheme/api.tl"
BRANCH = "dev"
LAYER_RE = re.compile(r"^//\s*LAYER\s+(\d+)", re.M)


def get(url, api=False):
    h = {"User-Agent": "fetch-layer"}
    if api:
        h["Accept"] = "application/vnd.github+json"
        if os.environ.get("GITHUB_TOKEN"):
            h["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
            return r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429) and api:
            sys.exit("Лимит GitHub API исчерпан. Подожди или задай GITHUB_TOKEN.")
        raise


_cache = {}


def tl_at(ref):
    if ref not in _cache:
        _cache[ref] = get(f"https://raw.githubusercontent.com/{REPO}/{ref}/{PATH}")
    return _cache[ref]


def layer_of(text):
    m = LAYER_RE.findall(text)
    return int(m[-1]) if m else -1


def commits_page(page):
    url = f"https://api.github.com/repos/{REPO}/commits?path={PATH}&sha={BRANCH}&per_page=100&page={page}"
    return [c["sha"] for c in json.loads(get(url, api=True))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("layer", type=int)
    ap.add_argument("-o", "--out")
    ap.add_argument("--stdout", action="store_true")
    ap.add_argument("--all", action="store_true", help="сохранить все версии схемы этого слоя")
    a = ap.parse_args()
    n = a.layer

    head = tl_at(BRANCH)
    cur = layer_of(head)
    if cur == n:
        shas, found = None, [(BRANCH, head)]          # слой текущий: актуальный файл и есть нужный
    elif cur < n:
        sys.exit(f"Слой {n} в {REPO}@{BRANCH} ещё не вышел: там слой {cur}.")
    else:
        shas, page = [], 1                            # коммиты, новые -> старые, пока не дойдём до слоя <= n
        while True:
            chunk = commits_page(page)
            if not chunk:
                break
            shas += chunk
            if layer_of(tl_at(chunk[-1])) <= n:
                break
            page += 1
        lo, hi = 0, len(shas) - 1                     # первый (самый новый) коммит со слоем <= n
        if layer_of(tl_at(shas[hi])) > n:
            sys.exit(f"Слой {n} старше доступной истории файла.")
        while lo < hi:
            mid = (lo + hi) // 2
            if layer_of(tl_at(shas[mid])) <= n:
                hi = mid
            else:
                lo = mid + 1
        if layer_of(tl_at(shas[lo])) != n:
            sys.exit(f"Слоя {n} в истории нет (слой после него: {layer_of(tl_at(shas[lo - 1])) if lo else cur}, "
                     f"до него: {layer_of(tl_at(shas[lo]))}).")
        found = [(shas[lo], tl_at(shas[lo]))]
        if a.all:                                     # все коммиты подряд с тем же слоем
            i = lo + 1
            while i < len(shas) and layer_of(tl_at(shas[i])) == n:
                found.append((shas[i], tl_at(shas[i])))
                i += 1

    if a.stdout:
        sys.stdout.write(found[0][1])
        return
    base = a.out or f"api_layer{n}.tl"
    for i, (ref, text) in enumerate(found):
        path = base if i == 0 else re.sub(r"(\.tl)?$", f".{ref[:8]}.tl", base, count=1)
        open(path, "w", encoding="utf-8", newline="\n").write(text)
        print(f"слой {n}: {path}  ({len(text)} байт, коммит {ref[:10]}"
              f"{'' if ref == BRANCH else ' https://github.com/' + REPO + '/blob/' + ref + '/' + PATH})")


if __name__ == "__main__":
    main()
