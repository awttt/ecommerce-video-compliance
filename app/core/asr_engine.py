"""录音文件识别引擎。免费资源包只抵扣通用引擎 16k_zh，大模型 2.0 另计。"""

ASR_ENGINE = "16k_zh_en_2.0"
FREE_ASR_ENGINE = "16k_zh"
ASR_ENGINES = frozenset({FREE_ASR_ENGINE, ASR_ENGINE})


def configured_engine(value: object) -> str:
    """免费通用引擎和大模型 2.0 保持原样。空值和其他名字用大模型 2.0。"""
    text = str(value or "").strip()
    if text in ASR_ENGINES:
        return text
    return ASR_ENGINE
