#!/usr/bin/env python3
"""
Поиск неработающих ссылок в самих плейлистах (tv/*.m3u и video/*.m3u).

m3u_checker.py проверяет только ссылки из источников; уже лежащие в плейлистах
он не перепроверяет. Этот скрипт проверяет именно их. Плейлисты НЕ изменяет,
только пишет отчёт link_report.tsv.

    python3 check_links.py                # всё: tv/ и video/
    python3 check_links.py tv             # только папка tv/
    python3 check_links.py tv/sport.m3u   # один файл

Вердикты:
    DEAD      — сервер отказал окончательно (404, 403, нет домена, порт закрыт…)
    BROKEN    — ответ есть, но потока нет (5xx, пустой плейлист, сегмент не отдаётся)
    NO_ANSWER — таймаут или обрыв связи в обоих проходах
    SKIPPED   — хост не ответил ни по одной ссылке из выборки, остальные не проверялись
"""
import sys
sys.dont_write_bytecode = True   # __pycache__ лежит в git, не пачкаем

import argparse
import csv
import glob
import logging
import os
import random
import re
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urljoin

import m3u_checker as mc

ROOT = os.path.dirname(os.path.abspath(__file__))
URL_RE = re.compile(r'^(#*)\s*((?:https?|rtmps?|rtsp)://\S.*)$', re.I)
SAMPLE = 20            # столько ссылок хоста пробуем сначала
CANARIES = ("https://www.google.com/generate_204", "https://github.com/", "https://ya.ru/")

# HEAD часть серверов отвергает (403/404), хотя GET отдаёт поток. Проверяем только GET.
mc._head_precheck = lambda *a, **k: None

# Пробелы и кириллицу в адресе кодируем, иначе urllib падает с «invalid URL»,
# не дойдя до сервера. Уже закодированное (%20) не трогаем, в отчёте адрес исходный.
_orig_make_request = mc._make_request
mc._make_request = lambda url, method: _orig_make_request(
    quote(url, safe="%/:=&?~#+!$,;'@()*[]"), method)

log = logging.getLogger("check_links")
log.addHandler(logging.NullHandler())
log.propagate = False


def read_entries(path):
    """(строка, канал, закомментирована, url) для каждой ссылки файла."""
    out, name = [], ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for no, line in enumerate(f, 1):
            line = line.strip()
            if "EXTINF" in line[:9]:
                name = mc._parse_extinf_name(line)
                continue
            m = URL_RE.match(line)
            if m:
                out.append((no, name, bool(m[1]), m[2].strip()))
    return out


def get(url, timeout, limit):
    with urllib.request.urlopen(mc._make_request(url, "GET"), timeout=timeout,
                                context=mc._INSECURE_SSL_CTX) as r:
        return r.geturl(), r.read(limit)


def deep_hls(url, timeout):
    """Плейлист открылся — дойти до сегмента. None = ок, иначе (вердикт, причина)."""
    try:
        for _ in range(3):
            base, data = get(url, timeout, 2_000_000)
            if not data.lstrip(b"\xef\xbb\xbf \r\n").startswith(b"#EXTM3U"):
                return None                      # не HLS, уже проверено magic-байтами
            text = data.decode("utf-8", "replace")
            items = [l.strip() for l in text.splitlines()
                     if l.strip() and not l.startswith("#")]
            if not items:
                return "BROKEN", "плейлист без сегментов"
            if "#EXT-X-STREAM-INF" in text:
                url = urljoin(base, items[0])
                continue
            seg = items[0] if "#EXT-X-ENDLIST" in text else items[-1]
            _, body = get(urljoin(base, seg), timeout, 1024)
            return None if body else ("BROKEN", "пустой сегмент")
        return None
    except Exception as e:
        code = getattr(e, "code", None)
        if code:
            return "BROKEN", f"плейлист открывается, поток нет: HTTP {code}"
        net, _, why = mc.classify_error(e)
        return ("NO_ANSWER" if net else "BROKEN"), f"плейлист открывается, поток нет: {why}"


def check(url, gate, timeout):
    """(вердикт, причина)"""
    ch = mc.SourceChannel(extinf_line="", url=url, name=url, source="")
    try:
        mc.check_stream(ch, timeout, log, False, gate, 0)
    except Exception as e:
        return "BROKEN", f"{type(e).__name__}: {e}"
    if ch.reachable:
        is_hls = ".m3u8" in url.lower() or "mpegurl" in (ch.content_type or "")
        if is_hls and url.lower().startswith("http"):
            with gate.sem(mc._host_of(url)):
                bad = deep_hls(url, timeout)
            if bad:
                return bad
        return "OK", ""
    if ch.net_error:
        return "NO_ANSWER", ch.check_error or ""
    return ("DEAD" if mc.dead_kind(ch) == "hard" else "BROKEN"), ch.check_error or ""


def run(urls, workers, per_host, timeout, title, results):
    gate = mc.HostGate(per_host)
    chans = mc._interleave_by_host(
        [mc.SourceChannel(extinf_line="", url=u, name="", source="") for u in urls])
    done, t0 = 0, time.time()
    pool = ThreadPoolExecutor(workers)
    futs = {pool.submit(check, c.url, gate, timeout): c.url for c in chans}
    try:
        for f in as_completed(futs):
            results[futs[f]] = f.result()
            done += 1
            if done % 50 == 0 or done == len(futs):
                bad = sum(1 for u in urls if results.get(u, ("OK",))[0] != "OK")
                print(f"\r  {title}: {done}/{len(futs)}, не работает {bad}, "
                      f"{time.time() - t0:.0f} с", end="", flush=True)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    print()


def online():
    for u in CANARIES:
        try:
            get(u, 8, 1)
            return True
        except Exception:
            pass
    return False


def main():
    ap = argparse.ArgumentParser(description="Поиск неработающих ссылок в плейлистах")
    ap.add_argument("paths", nargs="*", default=["tv", "video"])
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--workers", type=int, default=30)
    ap.add_argument("--report", default=os.path.join(ROOT, "link_report.tsv"))
    a = ap.parse_args()

    files = []
    for p in a.paths:
        p = p if os.path.exists(p) else os.path.join(ROOT, p)
        files += sorted(glob.glob(os.path.join(p, "*.m3u"))) if os.path.isdir(p) else [p]
    entries = [(os.path.relpath(f, ROOT), *e) for f in files for e in read_entries(f)]
    urls = list(dict.fromkeys(e[4] for e in entries))
    print(f"Файлов: {len(files)}, ссылок: {len(entries)}, уникальных: {len(urls)}")
    if not urls:
        sys.exit("Ссылок не нашлось.")
    if not online():
        sys.exit("Нет интернета (не отвечают google, github, ya.ru). Проверка отменена, "
                 "иначе всё попало бы в мёртвые.")

    # Крупные хосты: сначала выборка; если не ответила ни одна — остальные не трогаем.
    by_host = defaultdict(list)
    for u in urls:
        by_host[mc._host_of(u)].append(u)
    first, rest = [], {}
    for h, us in by_host.items():
        if len(us) > SAMPLE * 2:
            pick = set(random.sample(us, SAMPLE))
            first += [u for u in us if u in pick]
            rest[h] = [u for u in us if u not in pick]
        else:
            first += us

    res = {}
    interrupted = False

    def two_pass(batch, title):
        run(batch, a.workers, 4, a.timeout, title, res)
        bad = [u for u in batch if res[u][0] != "OK"]
        if bad:
            time.sleep(5)
            # второй проход мягче: ложные таймауты от нагрузки отсеиваются
            run(bad, max(4, a.workers // 2), 2, a.timeout * 2, title + ", повтор", res)

    try:
        two_pass(first, "Проверка")
        more = []
        for h, us in rest.items():
            probe = [res[u][0] for u in by_host[h] if u in res]
            if all(v in ("DEAD", "NO_ANSWER") for v in probe):
                why = Counter(res[u][1] for u in by_host[h] if u in res).most_common(1)[0][0]
                for u in us:
                    res[u] = ("SKIPPED", f"выборка {len(probe)} из {len(by_host[h])}: {why}")
            else:
                more += us
        if more:
            two_pass(more, "Крупные хосты")
    except KeyboardInterrupt:
        interrupted = True
        print("\nПрервано, сохраняю то, что успел проверить.")

    if not online():
        print("ВНИМАНИЕ: к концу проверки интернет пропал, отчёту верить нельзя.")

    rows = [(f, no, name, "запасная" if com else "активная", *res[u], u)
            for f, no, name, com, u in entries if u in res and res[u][0] != "OK"]
    with open(a.report, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["файл", "строка", "канал", "ссылка", "вердикт", "причина", "url"])
        w.writerows(rows)

    print(f"\n{'файл':<26}{'всего':>7}{'DEAD':>7}{'BROKEN':>8}{'NO_ANSWER':>11}{'SKIPPED':>9}")
    for fn in dict.fromkeys(e[0] for e in entries):
        c = Counter(r[4] for r in rows if r[0] == fn)
        total = sum(1 for e in entries if e[0] == fn)
        print(f"{fn:<26}{total:>7}{c['DEAD']:>7}{c['BROKEN']:>8}{c['NO_ANSWER']:>11}{c['SKIPPED']:>9}")
    if interrupted:
        print(f"Не проверено из-за остановки: {len(urls) - len(res)}")
    print(f"\nНе работает: {len(rows)} из {len(entries)}. Отчёт: {a.report}")
    sys.stdout.flush()
    os._exit(0)          # не ждать зависшие соединения


if __name__ == "__main__":
    main()
