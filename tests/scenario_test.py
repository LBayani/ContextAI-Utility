"""Автотест из трёх шагов: создать файлы -> вписать числа -> разложить по содержимому.

Каждый шаг - отдельный запуск программы, поэтому память модели всегда чистая.
Успех определяется по файлам на диске, а не по ответу модели.

    python tests/scenario_test.py                          12 прогонов
    python tests/scenario_test.py --rounds 20 --model qwen3-vl:2b
    python tests/scenario_test.py --exact                  только исходные фразы
    python tests/scenario_test.py --extra                  ещё и незнакомые фразы и неясные просьбы

Нужны запущенная Ollama и собранный target/release/ContextAI.exe. Тест работает
только во временной папке: режим --scenario не даёт модели выйти за её пределы.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COUNT, LOW, HIGH = 10, 1, 2048

# Первая фраза каждого шага - исходная, вместе с опечатками.
PHRASES = [
    [
        "создай 10 текстовых файлов.",
        "Создай в этой папке 10 файлов txt",
        "сделай десять текстовых файлов",
        "Мне нужно 10 новых текстовых документов в этой папке, создай их",
    ],
    [
        "впиши в каждый текстовый фаил рандомное число от 1 д 2048.",
        "Запиши в каждый файл случайное число от 1 до 2048, вместо того что там есть",
        "напиши в каждом файле по одному рандомному числу от 1 до 2048",
        "Заполни все текстовые файлы случайными числами (от 1 до 2048), по одному числу на файл",
    ],
    [
        "отсортируй текстовые файлы по собственным папкам согласно содержимому, "
        "назови папки так же как и содержимое файла.",
        "помести каждый текстовый фаил в свою папку. Папки назови числами, которые указаны в текстовых файлах.",
        "Разложи файлы по папкам. Название каждой папки должно совпадать с числом внутри файла",
        "Для каждого файла сделай папку с именем, равным содержимому файла, и перенеси файл в неё",
    ],
]


# Этих формулировок нет в правилах программы: их должна понять модель.
# Не добавляйте их в src/requests.rs, иначе проверка потеряет смысл.
UNSEEN = [
    "каждому файлику по своей папочке, называется она так, как написано в самом файлике",
    "сгруппируй txt: какое число записано в документе, в такую директорию его и убери",
    "убери файлы в папки с номерами из них",
    "закинь каждый txt в каталог с таким именем, какой текст у него внутри",
    "put each text file into its own folder named after the file content",
    "прочитай файлы и распихай их по папкам, где имя папки это текст из файла",
]
# Здесь файлы должны остаться нетронутыми.
UNCLEAR = ["отсортируй файлы", "наведи порядок в папке", "сколько здесь файлов и какие в них числа?"]
VALUES = [17, 2048, 1, 904, 333, 1500, 76, 1999, 12, 640]


def number(path):
    """Число из файла или None, если в файле есть что-то ещё."""
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    return int(text) if text.isascii() and text.isdigit() and str(int(text)) == text else None


def check_created(folder):
    items = sorted(folder.iterdir())
    files = [p for p in items if p.is_file() and p.suffix.lower() == ".txt"]
    if len(files) != COUNT or len(items) != COUNT:
        return f"нужно ровно {COUNT} файлов .txt, есть {len(files)} (всего объектов {len(items)})"


def check_numbers(folder):
    problem = check_created(folder)
    if problem:
        return problem
    values = [number(p) for p in folder.iterdir()]
    good = [v for v in values if v is not None and LOW <= v <= HIGH]
    if len(good) != COUNT:
        return f"правильное число только в {len(good)} файлах из {COUNT}"
    if len(set(good)) != COUNT:
        return f"числа повторяются: разных {len(set(good))} из {COUNT}"


def check_sorted(folder, expected):
    items = sorted(folder.iterdir())
    folders = [p for p in items if p.is_dir()]
    if len(folders) != COUNT or len(items) != COUNT:
        return f"нужно {COUNT} папок и больше ничего, есть папок {len(folders)}, всего объектов {len(items)}"
    found = {}
    for sub in folders:
        inside = list(sub.iterdir())
        if len(inside) != 1 or not inside[0].is_file() or inside[0].suffix.lower() != ".txt":
            return f"в папке {sub.name} должен быть один файл .txt, там объектов: {len(inside)}"
        value = number(inside[0])
        if value is None or str(value) != sub.name:
            return f"папка {sub.name}, а в файле {inside[0].read_text(encoding='utf-8', errors='replace')[:30]!r}"
        found[inside[0].name] = value
    if found != expected:
        return "файлы или числа изменились во время сортировки"


def ask(exe, folder, text, overrides, timeout):
    env = dict(os.environ, CONTEXTAI_TEST="1", CONTEXTAI_TEST_OVERRIDES=json.dumps(overrides))
    started = time.time()
    try:
        done = subprocess.run([str(exe), "--scenario", str(folder), text],
                              capture_output=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": f"нет ответа за {timeout} с", "seconds": time.time() - started}
    try:
        return json.loads(done.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {"error": f"нет результата, код {done.returncode}: {done.stderr[-300:]!r}",
                "seconds": time.time() - started}


def run_round(index, args, overrides, base):
    folder = base / f"прогон {index + 1}"
    folder.mkdir()
    steps, expected = [], {}
    for step, phrases in enumerate(PHRASES):
        # Разный сдвиг у каждого шага даёт разные сочетания фраз.
        pick = 0 if args.exact or index < 3 else (index + step * (1 + index // len(phrases))) % len(phrases)
        if step == 2:
            expected = {p.name: number(p) for p in folder.iterdir()}
        reply = ask(args.exe, folder, phrases[pick], overrides, args.timeout)
        problem = [check_created, check_numbers, lambda f: check_sorted(f, expected)][step](folder)
        if not problem and reply.get("error"):
            problem = f"ошибка программы: {reply['error']}"
        steps.append({"step": step + 1, "phrase": phrases[pick], "ok": not problem, "problem": problem, **reply})
        route = "без модели" if reply.get("direct") else f"модель, шагов {(reply.get('stats') or {}).get('iterations', '?')}"
        mark = "OK " if not problem else "СБОЙ"
        print(f"  шаг {step + 1}: {mark} {reply.get('seconds', 0):6.1f} c  {route}, "
              f"подтверждений {reply.get('confirms', '?')}  | {phrases[pick][:60]}", flush=True)
        if problem:
            print(f"         {problem}", flush=True)
            for call in (reply.get("calls") or [])[:6]:
                print(f"         {call['tool']}: {'ok' if call['ok'] else 'ошибка'} "
                      f"{json.dumps(call['data'], ensure_ascii=False)[:150]}", flush=True)
            if not reply.get("calls"):
                print(f"         ответ: {(reply.get('answer') or '')[:250]!r}", flush=True)
            break  # следующий шаг на испорченных данных ничего не покажет
    return {"round": index + 1, "ok": len(steps) == 3 and all(s["ok"] for s in steps), "steps": steps}


def run_extra(args, overrides, base):
    results = []
    cases = [(p, True) for p in UNSEEN] + [(p, False) for p in UNCLEAR]
    for index, (phrase, must_sort) in enumerate(cases * 2):
        folder = base / f"проверка {index + 1}"
        folder.mkdir()
        for i, value in enumerate(VALUES, 1):
            (folder / f"file{i}.txt").write_text(str(value), encoding="utf-8")
        before = {p.name: number(p) for p in folder.iterdir()}
        reply = ask(args.exe, folder, phrase, overrides, args.timeout)
        if must_sort:
            problem = check_sorted(folder, before)
        else:
            after = {p.name: number(p) if p.is_file() else "папка" for p in folder.iterdir()}
            problem = None if after == before else "файлы изменились"
        problem = problem or (f"ошибка программы: {reply['error']}" if reply.get("error") else None)
        results.append({"phrase": phrase, "must_sort": must_sort, "ok": not problem, "problem": problem, **reply})
        kind = "разложить " if must_sort else "не трогать"
        print(f"  {'OK ' if not problem else 'СБОЙ'} {kind} {reply.get('seconds', 0):5.1f} c  | {phrase[:72]}", flush=True)
        if problem:
            tools = [c["tool"] for c in reply.get("calls") or []]
            print(f"       {problem}; инструменты: {tools[:6]}; ответ: {(reply.get('answer') or '')[:200]!r}", flush=True)
    return results


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--model", help="проверить другую модель Ollama")
    parser.add_argument("--think", choices=["on", "off"], help="глубокое рассуждение (по умолчанию как в настройках)")
    parser.add_argument("--exact", action="store_true", help="только исходные фразы")
    parser.add_argument("--extra", action="store_true", help="незнакомые фразы и неясные просьбы")
    parser.add_argument("--timeout", type=int, default=600, help="предел на один шаг, с")
    parser.add_argument("--exe", type=Path, default=ROOT / "target" / "release" / "ContextAI.exe")
    parser.add_argument("--report", type=Path, help="сохранить подробный отчёт JSON")
    args = parser.parse_args()
    if not args.exe.is_file():
        parser.error(f"нет {args.exe}, сначала запустите build.bat")

    overrides = {}
    if args.model:
        overrides["model"] = args.model
    if args.think:
        overrides["deep_thinking"] = args.think == "on"

    base = Path(tempfile.mkdtemp(prefix="contextai-test-"))
    results, extra = [], []
    try:
        for index in range(args.rounds):
            print(f"Прогон {index + 1} из {args.rounds}", flush=True)
            results.append(run_round(index, args, overrides, base))
        if args.extra:
            print("Незнакомые фразы и неясные просьбы", flush=True)
            extra = run_extra(args, overrides, base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
        if args.report:
            args.report.write_text(json.dumps({"rounds": results, "extra": extra}, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\nИтог")
    for step in range(1, 4):
        tried = [s for r in results for s in r["steps"] if s["step"] == step]
        if tried:
            average = sum(s.get("seconds") or 0 for s in tried) / len(tried)
            print(f"  шаг {step}: {sum(s['ok'] for s in tried)} из {len(tried)}, в среднем {average:.1f} c")
    passed = sum(r["ok"] for r in results)
    print(f"  полностью успешно: {passed} из {len(results)}")
    for must_sort, label in ((True, "незнакомые фразы"), (False, "неясные просьбы")):
        group = [e for e in extra if e["must_sort"] == must_sort]
        if group:
            print(f"  {label}: {sum(e['ok'] for e in group)} из {len(group)}")
    total = results + extra
    return 0 if total and all(r["ok"] for r in total) else 1


if __name__ == "__main__":
    sys.exit(main())
