import os

__version__ = "0.1.2"


def tr(chinese: str, english: str) -> str:
    """管理命令通过 LANGUAGE 指明语言。Docker 中没有指明，两种都显示。"""
    language = os.environ.get("LANGUAGE", "")
    return chinese if language.startswith("zh") else english if language else f"{chinese}\n{english}"
