from pathlib import Path

from free_ocr.config import _env_files, _repo_root


def test_repo_root_points_at_source_checkout() -> None:
    root = _repo_root()
    assert root is not None, "源码运行时必须能定位仓库根"
    assert (root / "pyproject.toml").is_file()
    assert (root / "services").is_dir()


def test_env_files_are_cwd_independent(monkeypatch, tmp_path: Path) -> None:
    """`.env` 必须锚定仓库根，不能随工作目录漂移。

    回归用例：`env_file=".env"` 相对 CWD 解析时，从 `services/ocr` 启动读不到仓库根的
    `.env`，配在里面的 `FREE_OCR_*`（引擎、令牌、上限）会静默失效，全部回落到默认值。
    """
    root = _repo_root()
    assert root is not None
    monkeypatch.chdir(tmp_path)  # 模拟从任意目录启动

    files = _env_files()

    assert root / ".env" in files, "仓库根的 .env 必须在候选里"
    assert files == tuple(dict.fromkeys(files)), "候选不能重复"


def test_explicit_env_file_takes_lowest_priority(monkeypatch, tmp_path: Path) -> None:
    """FREE_OCR_ENV_FILE 指定后仍保留仓库根候选，就近覆盖仍生效。"""
    explicit = tmp_path / "custom.env"
    explicit.write_text("FREE_OCR_APP_PORT=9999\n", encoding="utf-8")
    monkeypatch.setenv("FREE_OCR_ENV_FILE", str(explicit))

    files = _env_files()

    assert explicit.resolve() in files
    root = _repo_root()
    if root is not None:
        assert root / ".env" in files
