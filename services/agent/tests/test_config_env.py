from pathlib import Path

from free_agent.config import _env_files, _repo_root


def test_repo_root_points_at_source_checkout() -> None:
    root = _repo_root()
    assert root is not None, "源码运行时必须能定位仓库根"
    assert (root / "pyproject.toml").is_file()
    assert (root / "services").is_dir()


def test_env_files_are_cwd_independent(monkeypatch, tmp_path: Path) -> None:
    """`.env` 必须锚定仓库根，不能随工作目录漂移。

    回归用例：`env_file=".env"` 相对 CWD 解析时，从 `services/agent` 启动会读不到
    仓库根的 .env，`java_base_url` 静默回落到 `http://free-gateway:8080`
    （Docker 服务名），在宿主机上必然 `getaddrinfo failed`。
    """
    root = _repo_root()
    assert root is not None
    monkeypatch.chdir(tmp_path)  # 模拟从任意目录启动

    files = _env_files()

    assert root / ".env" in files, "仓库根的 .env 必须在候选里"
    assert files == tuple(dict.fromkeys(files)), "候选不能重复"


def test_explicit_env_file_takes_lowest_priority(monkeypatch, tmp_path: Path) -> None:
    """FREE_AGENT_ENV_FILE 指定后仍保留仓库根候选，就近覆盖仍生效。"""
    explicit = tmp_path / "custom.env"
    explicit.write_text("FREE_AGENT_APP_PORT=9999\n", encoding="utf-8")
    monkeypatch.setenv("FREE_AGENT_ENV_FILE", str(explicit))

    files = _env_files()

    assert explicit.resolve() in files
    root = _repo_root()
    if root is not None:
        assert root / ".env" in files


def test_settings_fall_back_to_local_gateway_when_env_missing(monkeypatch) -> None:
    """没有任何 .env 时默认值是 Docker 服务名；此处只钉住「默认值仍是 free-gateway」，
    避免有人以为改默认值就能修好本地问题（真正修法是让 .env 能被找到）。
    """
    from free_agent.config import Settings

    monkeypatch.delenv("FREE_AGENT_JAVA_BASE_URL", raising=False)
    monkeypatch.setattr("free_agent.config._env_files", lambda: ())

    # 直接构造会走类上已绑定的 env_file，因此这里只断言字段默认值
    assert Settings.model_fields["java_base_url"].default == "http://free-gateway:8080"
