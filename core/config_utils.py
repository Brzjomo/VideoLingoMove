from ruamel.yaml import YAML
from typing import Any
import copy
import os, sys, re, shutil
import tempfile
import threading
from pathlib import Path

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 配置文件位置。可用环境变量 VIDEOLINGO_CONFIG 指向别处（便于测试或多环境切换）。
CONFIG_PATH = os.environ.get('VIDEOLINGO_CONFIG', 'config.yaml')
CONFIG_EXAMPLE_PATH = 'config.example.yaml'
config_lock = threading.Lock()

yaml = YAML()
yaml.preserve_quotes = True

_UNSET = object()
_CONFIG_CACHE: dict[str, Any] = {"path": None, "raw": None, "data": _UNSET}


def invalidate_config_cache() -> None:
    """清空 config.yaml 内存读缓存。"""
    _CONFIG_CACHE["path"] = None
    _CONFIG_CACHE["raw"] = None
    _CONFIG_CACHE["data"] = _UNSET

# 环境变量前缀。`api.key` -> VIDEOLINGO_API_KEY
ENV_PREFIX = 'VIDEOLINGO_'
# 尚未替换的占位符（模板里的值），命中即视为"未配置"
PLACEHOLDER_MARKERS = ('YOUR_', '密钥', 'your_', '<', '>')


def _write_config(data) -> None:
    """原子写 config.yaml：同目录临时文件 + os.replace，并保留一份 .bak。

    为什么不能直接 open(..., 'w')：写到一半断电/被杀，配置文件就被截断，
    下次启动所有 `load_key` 都拿到默认值，用户看起来像"设置全丢了"。
    这里先写临时文件并 fsync，再原子替换；替换前把旧文件复制成 config.yaml.bak。
    """
    target = Path(CONFIG_PATH)
    directory = target.parent if str(target.parent) else Path(".")
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if target.exists():
            shutil.copy2(target, target.with_name(target.name + ".bak"))
        os.replace(tmp_name, target)
        invalidate_config_cache()
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

def _to_env_name(key: str) -> str:
    """把配置键路径转成环境变量名：`api.key` -> `VIDEOLINGO_API_KEY`"""
    return ENV_PREFIX + re.sub(r'[^0-9A-Za-z]+', '_', key).upper()


def _expand_env(value: Any) -> Any:
    """展开字符串中的 ${VAR} 引用（未定义时替换为空串）。"""
    if not isinstance(value, str) or '${' not in value:
        return value
    return re.sub(r'\$\{([^}]+)\}', lambda m: os.environ.get(m.group(1).strip(), ''), value)


def _read_config() -> Any:
    """读取并解析 config.yaml；文件缺失时从 config.example.yaml 引导创建。

    读取时会按需创建配置文件（首次运行友好），且**不**写入任何内容。
    """
    if not os.path.exists(CONFIG_PATH):
        if os.path.exists(CONFIG_EXAMPLE_PATH):
            shutil.copy2(CONFIG_EXAMPLE_PATH, CONFIG_PATH)
            # 注意：这里只用 ASCII 输出。Windows 控制台默认 GBK，
            # 打印 emoji 会抛 UnicodeEncodeError（见 devdocs 已知问题）。
            print(f"[config] {CONFIG_PATH} not found; created it from {CONFIG_EXAMPLE_PATH}. "
                  f"Fill in your API keys, or provide them via the {ENV_PREFIX}API_KEY "
                  f"environment variable.")
        else:
            raise FileNotFoundError(
                f"找不到配置文件 {CONFIG_PATH}，也找不到模板 {CONFIG_EXAMPLE_PATH}。"
                "请从版本库获取 config.example.yaml。"
            )
    with open(CONFIG_PATH, 'r', encoding='utf-8') as file:
        return yaml.load(file)


def _read_config_cached() -> Any:
    """按路径与原始字节缓存读取 config.yaml，避免高频重复 YAML 解析。"""
    if not os.path.exists(CONFIG_PATH):
        data = _read_config()
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, 'rb') as file:
                raw = file.read()
            _CONFIG_CACHE["path"] = os.path.abspath(CONFIG_PATH)
            _CONFIG_CACHE["raw"] = raw
            _CONFIG_CACHE["data"] = data
        return data
    resolved_path = os.path.abspath(CONFIG_PATH)
    with open(CONFIG_PATH, 'rb') as file:
        raw = file.read()
    if (
        _CONFIG_CACHE["path"] == resolved_path
        and _CONFIG_CACHE["raw"] == raw
        and _CONFIG_CACHE["data"] is not _UNSET
    ):
        return _CONFIG_CACHE["data"]
    data = yaml.load(raw.decode('utf-8'))
    _CONFIG_CACHE["path"] = resolved_path
    _CONFIG_CACHE["raw"] = raw
    _CONFIG_CACHE["data"] = data
    return data


def _coerce_env(raw: str) -> Any:
    """环境变量一律是字符串，这里做最小化类型还原。

    只处理明确的布尔与数字（整数/浮点），其余原样返回字符串。
    这样 `VIDEOLINGO_MAX_WORKERS=8` 得到的是 int 8 而不是 "8"。
    """
    text = raw.strip()
    lowered = text.lower()
    if lowered == 'true':
        return True
    if lowered == 'false':
        return False
    if re.fullmatch(r'[+-]?\d+', text):
        return int(text)
    if re.fullmatch(r'[+-]?\d*\.\d+([eE][+-]?\d+)?', text):
        return float(text)
    return raw


def load_key(key: str) -> Any:
    """读取配置项。

    优先级（高 → 低）：
      1. 环境变量 `VIDEOLINGO_<KEY>`（点号转下划线、大写），例如 `api.key` → `VIDEOLINGO_API_KEY`
      2. `config.yaml` 中的值（其中的 `${VAR}` 会被展开）
      3. 报错（键不存在）

    这样密钥可以完全不落盘：只要设置环境变量即可覆盖文件里的占位符。
    注意：环境变量是字符串，布尔与数字会被 `_coerce_env()` 还原类型。
    """
    env_name = _to_env_name(key)
    if env_name in os.environ and os.environ[env_name] != '':
        return _coerce_env(os.environ[env_name])

    with config_lock:
        data = _read_config_cached()
        keys = key.split('.')
        value = data
        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                raise KeyError(f"Key '{k}' not found in configuration")
        if isinstance(value, (dict, list)):
            value = copy.deepcopy(value)
    return _expand_env(value)


def load_key_or(key: str, default: Any = None) -> Any:
    """读取配置项，键不存在时返回 default 而不抛 KeyError。

    用于"模板新增的键在已存在的旧 config.yaml 里还没有"的场景：
    `_read_config()` 只会在文件**缺失**时从 config.example.yaml 引导，
    已经存在的旧文件不会自动补键。
    """
    try:
        return load_key(key)
    except KeyError:
        return default


def _apply_key_update(data: Any, key: str, new_value: Any, add_missing: bool = False) -> bool:
    """在内存配置树上更新单个键值；返回是否发生写入或已命中目标。"""
    keys = key.split('.')
    current = data
    for k in keys[:-1]:
        if isinstance(current, dict) and k in current:
            current = current[k]
        elif add_missing and isinstance(current, dict):
            current[k] = {}
            current = current[k]
        else:
            return False

    if isinstance(current, dict) and keys[-1] in current:
        current[keys[-1]] = new_value
        # 手动改识别语言时，原子地把 detected_language 一起对齐。
        # 否则切换语言后残留的旧检测值会继续影响提示词与 spaCy 模型
        # （见 devdocs 已知问题：侧边栏「识别语言」切换后提示词仍用旧语言）。
        # 选择 "auto" 时不覆盖：此时应交给下一次转录写入真实检测结果。
        if key == "whisper.language" and new_value != "auto" and "detected_language" in current:
            current["detected_language"] = new_value
        return True
    if add_missing and isinstance(current, dict):
        current[keys[-1]] = new_value
        return True
    raise KeyError(f"Key '{keys[-1]}' not found in configuration")


def update_key(key: str, new_value: Any, add_missing: bool = False) -> bool:
    """写入配置；`add_missing=True` 时不存在的中层键会自动建出来。

    旧版本对缺失键直接抛 KeyError，导致"新版本新增的 asr.* / pricing.* 键在旧
    config.yaml 里写不进去"——迁移时必须兼容老配置文件。
    """
    with config_lock:
        data = _read_config()
        applied = _apply_key_update(data, key, new_value, add_missing=add_missing)
        if not applied:
            return False
        _write_config(data)
        invalidate_config_cache()
        return True


def update_keys(updates: dict[str, Any], add_missing: bool = False) -> bool:
    """批量更新配置并仅执行一次原子写盘，避免设置保存时几十次连续 fsync。"""
    if not updates:
        return True
    with config_lock:
        data = _read_config()
        changed = False
        for key, new_value in updates.items():
            if _apply_key_update(data, key, new_value, add_missing=add_missing):
                changed = True
        if not changed:
            return False
        _write_config(data)
        invalidate_config_cache()
        return True


def get_source_language() -> str:
    """解析"实际生效的源语言"，作为全流程唯一判定点。

    规则：
      - `whisper.language` 是明确的语言代码时，一律以它为准；
      - 只有它是 `auto`（或空）时，才回退到 ASR 写入的 `whisper.detected_language`。

    此前 `prompts_storage.py` 无条件读 `detected_language`，而侧边栏切换识别
    语言时只写 `whisper.language`，于是出现"切成 en 之后提示词仍声称源语言是
    zh、spaCy 也仍加载中文模型"的错配。
    """
    language = load_key_or("whisper.language")
    if not isinstance(language, str) or not language.strip() or language.strip() == "auto":
        language = load_key_or("whisper.detected_language")
    if not isinstance(language, str) or not language.strip() or language.strip() == "auto":
        raise ValueError(
            "源语言未知：请先在侧边栏选择识别语言，或先运行一次转录以自动检测。"
        )
    return language.strip()


# basic utils
def get_joiner(language):
    if language in load_key('language_split_with_space'):
        return " "
    elif language in load_key('language_split_without_space'):
        return ""
    else:
        raise ValueError(f"Unsupported language code: {language}")


def is_placeholder(value: Any) -> bool:
    """判断某个配置值是否仍是模板占位符（用于 UI 提示"未配置"）。"""
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if stripped == '':
        return True
    return any(marker in stripped for marker in PLACEHOLDER_MARKERS)


def use_llm_sentence_split() -> bool:
    """是否使用 LLM 优化断句（step3_2 按句意切分、step5 切超长行）。

    单一判定点：`llm_sentence_split` 关掉就是**完全不用 LLM**，翻译模式与仅转录
    模式一致（关掉后 step3_2 用 spaCy 结果、step5 用标点就近机械切分）。
    """
    try:
        return bool(load_key("llm_sentence_split"))
    except KeyError:
        return True


def auto_length_by_language() -> bool:
    """字幕长度是否**按语言自动取档**（单一判定点，UI 与 step3_2/step5 共用）。

    打开（默认）：切语言即按档位覆盖 `subtitle.max_length` / `max_split_length`，
    且**运行期按当前语言现算** —— config 里那两个值只是"当前语言的落盘副本"，
    手改无效（要手填请先关掉这个开关）。
    关闭：完全按手填值走（单一 `max_length`：源文按字符数、译文按宽度 × multiplier），
    切换语言不改动。

    档位表与取档规则见 `core/subtitle_limits.py`。
    """
    try:
        return bool(load_key("subtitle.auto_length_by_language"))
    except KeyError:
        return True


def align_allow_rewrite() -> bool:
    """对齐阶段是否允许"轻改写"（单一判定点：提示词与校验共用一个语义）。

    开（默认）：对齐提示词允许在切点做**最小必要**调整，让两条字幕各自"不悬空"；
    校验按"轻改写护栏"走（拦重复/漏译/长度暴涨/碎片，见 `subtitle_split.check_align_parts`）。
    关：提示词换成严格模式（**不许改一个字**），校验要求拼接逐字等于整句译文。

    2026-09-20 用户实测发现：开关原先只切换校验严格度，提示词文本恒定写着"允许轻改写"，
    于是关掉它时模型仍会先改写一次 → 被拦 → 靠回注原因改回逐字切，白多一次往返。现在两处
    都由本函数判定，语义一致。
    """
    try:
        return bool(load_key("subtitle.align_allow_rewrite"))
    except Exception:
        return True


def polish_translation() -> bool:
    """是否在 step5 之后做"字幕润色"（`subtitle.polish_translation`，**默认关**）。

    2026-09-21 用户要求：这步是额外的 LLM 调用（每批一次），必须由侧边栏开关显式打开才跑。
    打开后 step5.2 会把最终行逐条润色（只改措辞、不改信息，护栏见 `subtitle_split.polish_ok`），
    产物落在 `output/log/translation_results_polished.xlsx`；step6 只有在**开关打开且行数一致**
    时才优先读它 —— 所以关掉开关即恢复未润色字幕，不需要重跑 step5。
    """
    try:
        return bool(load_key("subtitle.polish_translation"))
    except Exception:
        return False


def polish_thinking() -> bool:
    """润色时是否允许模型**思考**（`subtitle.polish_thinking`，默认 True）。

    2026-09-21 用户要求把这个取舍做成开关（侧边栏，在润色开关下面）。实测（deepseek-flash，
    20 行一批）：开思考 ≈ 1,200 prompt + 19,400 completion（其中 18,800 是 reasoning）；
    关思考 ≈ 1,220 + 568（−91% tokens）。代价是关思考版更激进地压缩、会丢词
    （`自由职业手办原型师` → `自由手办原型师`），所以 step5.2 在关思考时自动把覆盖率门槛提到
    `subtitle_split.POLISH_COVERAGE_MIN_NO_THINKING`，回退的行也就更多。
    """
    try:
        return bool(load_key("subtitle.polish_thinking"))
    except Exception:
        return True


def polish_long_lines_only() -> bool:
    """是否只润色"有分句的长行"（`subtitle.polish_long_lines_only`，默认 False）。

    打开后，宽度不足一行的短句、以及整行没有逗号/顿号（没有分句）的行都原样保留 ——
    用户 2026-09-21 要的省 token 方式：判据见 `subtitle_split.needs_polish_long_line`。
    """
    try:
        return bool(load_key("subtitle.polish_long_lines_only"))
    except Exception:
        return False


if __name__ == "__main__":
    print(load_key('language_split_with_space'))


def assign_key(target_key: str, source_key: str) -> bool:
    with config_lock:
        data = _read_config()

        source_keys = source_key.split('.')
        target_keys = target_key.split('.')
        source_value = data
        for k in source_keys:
            if isinstance(source_value, dict) and k in source_value:
                source_value = source_value[k]
            else:
                raise KeyError(f"Key '{k}' not found in configuration")

        current = data
        for k in target_keys[:-1]:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                return False

        if isinstance(current, dict) and target_keys[-1] in current:
            current[target_keys[-1]] = source_value
            _write_config(data)
            invalidate_config_cache()
            return True
        else:
            raise KeyError(f"Key '{target_keys[-1]}' not found in configuration")
