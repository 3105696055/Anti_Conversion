"""
Anti_conver CLI entry point.
"""
from __future__ import annotations

import asyncio
import argparse
import sys
from pathlib import Path

from anti_conver import __version__
from anti_conver.config import get_settings, validate_runtime_settings
from anti_conver.core.scoring import SCORING_DIMENSIONS, MIN_PASSING_SCORE


async def main() -> int:
    args = sys.argv[1:]

    if not args or args[0] in {"--help", "-h"}:
        print_help()
        return 0

    command = args[0]
    if command == "--version":
        print(f"anti_conver {__version__}")
        return 0

    try:
        if command == "start":
            return await cmd_start(args[1:])
        if command == "analyze":
            return await cmd_analyze(args[1:])
        if command == "web":
            return cmd_web(args[1:])
    except ValueError as exc:
        print(f"配置错误: {exc}")
        return 1
    except Exception as exc:
        print(f"错误: {exc}")
        return 1

    print(f"Unknown command: {command}")
    print_help()
    return 1


async def cmd_start(args: list[str]) -> int:
    """Print runtime configuration status."""
    settings = get_settings()
    issues = validate_runtime_settings(settings)

    print("Anti_conver 配置检查")
    print("-" * 40)
    print(f"Provider: {settings.provider}")
    print(f"模型: {settings.model}")
    print(f"Base URL: {settings.base_url or '(provider default)'}")
    print(f"API Key: {'已设置' if settings.api_key else '未设置'}")

    if issues:
        print("\n需要处理的问题:")
        for issue in issues:
            print(f"  - {issue}")
    else:
        print("\n配置可用。")

    return 0


async def cmd_analyze(args: list[str]) -> int:
    """Analyze content through adversarial loop."""
    parser = argparse.ArgumentParser(prog="anti_conver analyze")
    parser.add_argument("content", nargs="+", help="Content to analyze")
    parser.add_argument("--topic", default="", help="Topic or claim being analyzed")
    parser.add_argument("--file", default="", help="Read content from file")
    parsed = parser.parse_args(args)

    settings = get_settings()
    issues = validate_runtime_settings(settings)
    if issues:
        print("配置未完成:")
        for issue in issues:
            print(f"  - {issue}")
        return 1

    if parsed.file:
        content = Path(parsed.file).read_text(encoding="utf-8").strip()
    else:
        content = " ".join(parsed.content)

    if not content:
        print("错误: 需要提供分析内容")
        return 1

    topic = parsed.topic or "用户论证"

    from anti_conver.core.engine import AntiConver

    print(f"主题: {topic}")
    print(f"内容长度: {len(content)} 字符")
    print(f"Provider: {settings.provider} | Model: {settings.model}")
    print("-" * 40)

    engine = AntiConver(max_rounds=settings.max_rounds, min_rounds=settings.min_rounds)
    result = await engine.analyze(topic=topic, content=content)

    print(f"\n分析完成 ({result.rounds} 轮)")
    print(f"判浅结果: {'通过' if result.passed else '未通过'}")
    print(f"原因: {result.pass_reason}")
    print(f"深度评分: {result.total_score:.1f}/{len(SCORING_DIMENSIONS) * 10}")
    for dim, score in result.scores.items():
        bar = "█" * int(score) + "░" * (10 - int(score))
        status = "✓" if score >= MIN_PASSING_SCORE else "✗"
        print(f"  {dim}: {bar} {score:.0f}/10 {status}")

    if result.criticisms:
        print(f"\n质疑数量: {len(result.criticisms)}")
        for i, c in enumerate(result.criticisms[:5], 1):
            threat = c.get("threat_level", "?")
            track = c.get("track", "")
            track_tag = f"[{track}] " if track else ""
            print(f"  {i}. [{c.get('dimension', '?')}] [{threat}] {track_tag}{c.get('question', '')[:80]}")

    if result.depth_questions:
        print(f"\n深度追问 ({len(result.depth_questions)}):")
        for q in result.depth_questions[:5]:
            dim = q.get("source_dimension", "?")
            print(f"  [{dim}] [{q.get('status', '?')}] {q.get('question', '')[:80]}")

    if result.recommendations:
        print(f"\n建议:")
        for r in result.recommendations[:5]:
            print(f"  - {r}")

    return 0


def cmd_web(args: list[str]) -> int:
    """Start web UI server."""
    parser = argparse.ArgumentParser(prog="anti_conver web")
    parser.add_argument("--host", default="127.0.0.1", help="Server host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Server port (default: 8765)")
    parsed = parser.parse_args(args)

    settings = get_settings()
    issues = validate_runtime_settings(settings)
    if issues:
        print("配置警告:")
        for issue in issues:
            print(f"  - {issue}")
        print()

    from anti_conver.web import serve
    serve(host=parsed.host, port=parsed.port)
    return 0


def print_help() -> None:
    print(f"""
Anti_conver v{__version__} — 对抗性深度分析系统

用法: anti_conver <命令> [选项]

命令:
  start               检查当前运行配置
  analyze <内容>       对内容进行对抗性分析
  web                 启动 Web 界面（分析报告 UI）

示例:
  anti_conver start
  anti_conver analyze "深圳电动车治理的深层矛盾"
  anti_conver analyze --topic "算法歧视" --file ./argument.txt
  anti_conver web
  anti_conver web --port 8080

更多帮助: anti_conver --help
""".strip())


def cli_main() -> None:
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
    except Exception as exc:
        print(f"错误: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    cli_main()
