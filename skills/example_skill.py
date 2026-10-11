"""
Пример пользовательского скила для ContextAI.
Любая публичная функция с docstring становится инструментом модели.
"""

def calculate(expression: str) -> str:
    """Безопасный калькулятор простых математических выражений."""
    import math
    allowed = {
        "sin": math.sin, "cos": math.cos, "sqrt": math.sqrt,
        "pi": math.pi, "e": math.e, "abs": abs, "round": round
    }
    try:
        # Разрешаем только базовую арифметику
        code = compile(expression, "<string>", "eval")
        for name in code.co_names:
            if name not in allowed:
                return f"Запрещенная функция или переменная: {name}"
        res = eval(code, {"__builtins__": {}}, allowed)
        return str(res)
    except Exception as e:
        return f"Ошибка вычисления: {e}"
