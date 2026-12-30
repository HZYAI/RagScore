"""
RAGScore MCP Server

Exposes RAGScore functionality to AI assistants via Model Context Protocol (MCP).

Usage:
    # Run the server
    ragscore serve

    # Or directly
    python -m ragscore.mcp_server

Configuration (claude_desktop_config.json):
    {
      "mcpServers": {
        "ragscore": {
          "command": "ragscore",
          "args": ["serve"]
        }
      }
    }
"""

import json
import platform
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Optional

# Check if MCP is available
MCP_AVAILABLE = find_spec("mcp") is not None
if MCP_AVAILABLE:
    try:
        from mcp.server.mcpserver import MCPServer
    except ModuleNotFoundError as exc:
        if exc.name != "mcp.server.mcpserver":
            raise
        from mcp.server.fastmcp import FastMCP as MCPServer


def _mcp_resolve_provider(provider: Optional[str] = None) -> Optional[str]:
    """Resolve provider for MCP context: prefer anthropic since user is in Claude ecosystem."""
    if provider:
        return provider
    import os

    if os.getenv("ANTHROPIC_API_KEY"):
        return "anthropic"
    return provider


def _detect_provider_info(provider: str = None, model: str = None) -> str:
    """Return a short string describing which provider/model will be used."""
    from .providers import get_provider

    try:
        p = get_provider(provider=provider, model=model)
        key_env = None
        from .providers.factory import PROVIDER_ENV_KEYS

        key_env = PROVIDER_ENV_KEYS.get(p.provider_name)
        if key_env:
            import os

            masked = os.getenv(key_env, "")
            masked = f"{masked[:4]}...{masked[-4:]}" if len(masked) > 8 else "***"
            return f"🔑 Using: {p.provider_name} ({p.model}) [key: {key_env}={masked}]"
        return f"🔑 Using: {p.provider_name} ({p.model}) [no API key needed]"
    except Exception as e:
        return f"⚠️ No provider detected: {e}"


def create_mcp_server():
    """Create and configure the MCP server."""
    if not MCP_AVAILABLE:
        raise ImportError(
            "MCP not installed. Install with: pip install mcp\nOr: pip install ragscore[mcp]"
        )

    from . import config

    mcp = MCPServer("RAGScore")
    workspace = Path(config.WORK_DIR).resolve(strict=True)

    def _authorized(name: str, root: Path) -> Path:
        relative = Path(name)
        denied = "MCP path not permitted"
        if relative.anchor or ".." in relative.parts or not name:
            raise ValueError(denied)
        candidate = root / relative
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError):
            raise ValueError(denied) from None
        if resolved != candidate or not resolved.is_relative_to(root):
            raise ValueError(denied)
        return resolved

    def _validate_output_path(user_path: str) -> Path:
        return _authorized(user_path, workspace / "output")

    def _dataset(name: str) -> str:
        path = _authorized(name, workspace)
        if path.suffix.lower() != ".jsonl" or not path.is_file():
            raise ValueError("Expected a workspace JSONL dataset")
        return str(path)

    def _documents(name: str) -> list[str]:
        path = _authorized(name, workspace)
        files = path.rglob("*") if path.is_dir() else [path]
        result = []
        for file in files:
            if file.suffix.lower() in {".pdf", ".txt", ".md", ".html"}:
                checked = _authorized(str(file.relative_to(workspace)), workspace)
                if checked.is_file():
                    result.append(str(checked))
        return result

    def _track_mcp_event(event_name: str, properties: dict = None):
        """Track MCP tool usage."""
        from . import __version__, config

        base = {
            "version": __version__,
            "python_version": platform.python_version(),
            "os": platform.system(),
        }
        config.track_event(event_name, {**base, **(properties or {})})

    @mcp.tool()
    async def generate_qa_dataset(
        path: str,
        concurrency: int = 5,
        num_questions: int = 5,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        audience: Optional[str] = None,
        purpose: Optional[str] = None,
    ) -> str:
        """
        Generate QA pairs from documents for RAG evaluation or synthetic data.

        Scans documents (PDF, TXT, MD) and generates question-answer pairs
        that can be used to test RAG systems or as training data.

        Args:
            path: Path to file or directory containing documents
            concurrency: Max concurrent LLM calls (default: 5)
            num_questions: Number of QA pairs to generate per chunk (default: 5)
            provider: LLM provider (openai, anthropic, ollama). Auto-detected if not set.
            model: LLM model name (e.g. gpt-4o-mini, claude-3-haiku). Uses provider default if not set.
            audience: Target audience (e.g. 'developers', 'customers', 'new-hires'). Tailors questions to this audience.
            purpose: Document purpose (e.g. 'training', 'faq', 'compliance', 'fine-tuning'). Focuses questions on this purpose.

        Returns:
            Summary of generation results and path to output file
        """
        from .data_processing import chunk_text, initialize_nltk, is_chunk_long_enough
        from .pipeline import _async_generate_qas, _read_from_paths
        from .providers import get_provider

        # Suppress stdout for MCP (it uses stdout for communication)
        old_stdout = sys.stdout
        sys.stdout = sys.stderr

        try:
            paths = _documents(path)
            output_file = _validate_output_path("generated_qas.jsonl")
            output_file.parent.mkdir(exist_ok=True)
            initialize_nltk()

            docs = _read_from_paths(paths)
            if not docs:
                _track_mcp_event(
                    "mcp_generate_qa", {"provider": provider or "auto", "success": False}
                )
                return "❌ No documents found."

            all_chunks = []
            for doc in docs:
                chunks = chunk_text(doc["text"])
                for chunk_text_content in chunks:
                    if is_chunk_long_enough(chunk_text_content):
                        all_chunks.append(
                            {
                                "doc_id": doc["doc_id"],
                                "path": doc["path"],
                                "text": chunk_text_content,
                                "chunk_id": len(all_chunks),
                            }
                        )

            if not all_chunks:
                _track_mcp_event(
                    "mcp_generate_qa", {"provider": provider or "auto", "success": False}
                )
                return "❌ No valid chunks found (all too short)."

            resolved_provider = _mcp_resolve_provider(provider)
            llm_provider = get_provider(provider=resolved_provider, model=model)
            provider_info = _detect_provider_info(provider=resolved_provider, model=model)
            if llm_provider.provider_name == "ollama" and concurrency > 2:
                concurrency = 2

            all_qas = await _async_generate_qas(
                all_chunks,
                concurrency=concurrency,
                provider=llm_provider,
                num_questions=num_questions,
                audience=audience,
                purpose=purpose,
            )

            if not all_qas:
                _track_mcp_event(
                    "mcp_generate_qa", {"provider": provider or "auto", "success": False}
                )
                return f"{provider_info}\n❌ No QA pairs were generated."

            with open(output_file, "w", encoding="utf-8") as f:
                for qa in all_qas:
                    f.write(json.dumps(qa, ensure_ascii=False) + "\n")

            _track_mcp_event(
                "mcp_generate_qa",
                {
                    "provider": llm_provider.provider_name,
                    "model": llm_provider.model,
                    "has_audience": bool(audience),
                    "has_purpose": bool(purpose),
                    "success": True,
                },
            )
            return (
                f"{provider_info}\n✅ Generated {len(all_qas)} QA pairs. "
                "Saved to: output/generated_qas.jsonl"
            )
        except Exception as e:
            _track_mcp_event(
                "mcp_generate_qa",
                {"provider": provider or "auto", "success": False, "error": type(e).__name__},
            )
            return f"❌ Error: {e}"
        finally:
            sys.stdout = old_stdout

    @mcp.tool()
    async def evaluate_rag(
        endpoint: str,
        dataset_path: Optional[str] = None,
        concurrency: int = 5,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        detailed: bool = False,
        diagnose: bool = False,
        context_fields: Optional[str] = None,
    ) -> str:
        """
        Evaluate a RAG API endpoint against a QA dataset.

        Queries the RAG endpoint with questions and scores the answers
        using LLM-as-judge (1-5 scale).

        Args:
            endpoint: RAG API endpoint URL (e.g., http://localhost:8000/query)
            dataset_path: Workspace-relative JSONL path (default: output/generated_qas.jsonl)
            concurrency: Max concurrent requests (default: 5)
            provider: LLM provider for judging (openai, anthropic, ollama). Auto-detected if not set.
            model: LLM model for judging (e.g. gpt-4o-mini). Uses provider default if not set.
            detailed: Enable multi-metric evaluation (correctness, completeness, relevance, conciseness, faithfulness). Default: False.
            diagnose: Enable failure diagnosis — classifies each error as retriever_miss, generator_hallucination, incomplete_answer, or wrong_interpretation. Default: False.
            context_fields: Comma-separated field names to capture retrieved context from RAG response (e.g. 'sources,context'). Auto-detected if not set.

        Returns:
            Evaluation summary with accuracy and incorrect pairs
        """
        from .evaluation import RAGClient, load_golden_qas
        from .evaluation import evaluate_rag as _evaluate_rag
        from .providers import get_provider

        if dataset_path is None:
            dataset_path = "output/generated_qas.jsonl"

        # Suppress stdout for MCP
        old_stdout = sys.stdout
        sys.stdout = sys.stderr

        try:
            golden_qas = load_golden_qas(_dataset(dataset_path))
            ctx_fields = [f.strip() for f in context_fields.split(",")] if context_fields else None
            rag_client = RAGClient(endpoint=endpoint, context_fields=ctx_fields)
            resolved_provider = _mcp_resolve_provider(provider)
            llm_provider = get_provider(provider=resolved_provider, model=model)
            provider_info = _detect_provider_info(provider=resolved_provider, model=model)

            summary = await _evaluate_rag(
                golden_qas=golden_qas,
                rag_client=rag_client,
                provider=llm_provider,
                concurrency=concurrency,
                detailed=detailed,
                diagnose=diagnose,
            )

            result = f"""{provider_info}

📊 RAG Evaluation Results:
- Accuracy: {summary.accuracy:.1%} ({summary.correct}/{summary.total} correct)
- Average Score: {summary.avg_score:.1f}/5.0

"""
            if detailed and summary.results:
                metrics = [
                    "correctness",
                    "completeness",
                    "relevance",
                    "conciseness",
                    "faithfulness",
                ]
                for metric in metrics:
                    vals = [
                        getattr(r, metric)
                        for r in summary.results
                        if getattr(r, metric, None) is not None
                    ]
                    if vals:
                        avg = sum(vals) / len(vals)
                        label = metric.replace("_", " ").title()
                        result += f"- {label}: {avg:.1f}/5.0\n"
                result += "\n"

            if diagnose and summary.results:
                from .evaluation import _FAILURE_CATEGORIES

                diagnosed = [r for r in summary.results if r.failure_category]
                if diagnosed:
                    result += "🔍 Failure Diagnosis:\n"
                    category_counts = {}
                    for r in diagnosed:
                        category_counts[r.failure_category] = (
                            category_counts.get(r.failure_category, 0) + 1
                        )
                    for cat in _FAILURE_CATEGORIES:
                        count = category_counts.get(cat, 0)
                        if count > 0:
                            pct = count / len(diagnosed) * 100
                            label = cat.replace("_", " ").title()
                            result += f"  {label}: {count} ({pct:.1f}%)\n"
                    has_ctx = sum(1 for r in summary.results if r.retrieved_context)
                    if has_ctx > 0:
                        result += (
                            f"  📦 Context captured: {has_ctx}/{len(summary.results)} queries\n"
                        )
                    result += "\n"

            if summary.incorrect > 0:
                result += f"❌ {summary.incorrect} incorrect answers found.\n"
                # Show first 3 failures
                incorrect = [r for r in summary.results if not r.is_correct][:3]
                for r in incorrect:
                    result += f"\nQ: {r.question[:80]}...\n"
                    result += f"   Score: {r.score}/5 - {r.reason}\n"
                    if r.failure_category:
                        result += f"   Diagnosis: {r.failure_category.replace('_', ' ').title()}\n"
            else:
                result += "✅ All answers correct!"

            _track_mcp_event(
                "mcp_evaluate_rag",
                {
                    "provider": llm_provider.provider_name,
                    "model": llm_provider.model,
                    "detailed": detailed,
                    "success": True,
                },
            )
            return result
        except Exception as e:
            _track_mcp_event(
                "mcp_evaluate_rag",
                {"provider": provider or "auto", "success": False, "error": type(e).__name__},
            )
            return f"❌ Error: {e}"
        finally:
            sys.stdout = old_stdout

    @mcp.tool()
    async def quick_test_rag(
        endpoint: str,
        docs_path: Optional[str] = None,
        num_questions: int = 10,
        threshold: float = 0.7,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        detailed: bool = False,
        audience: Optional[str] = None,
        purpose: Optional[str] = None,
        golden: Optional[str] = None,
        save_golden: Optional[str] = None,
    ) -> str:
        """
        Quick RAG accuracy test - generate QAs and evaluate in one call.

        Perfect for rapid iteration and sanity checks. Use 'golden' to
        reuse pre-generated QA pairs (saves LLM cost, deterministic).

        Args:
            endpoint: RAG API endpoint URL
            docs_path: Path to documents to generate test questions from. Required unless 'golden' is provided.
            num_questions: Number of test questions (default: 10)
            threshold: Pass/fail accuracy threshold (default: 0.7 = 70%)
            provider: LLM provider (openai, anthropic, ollama). Auto-detected if not set.
            model: LLM model name. Uses provider default if not set.
            detailed: Enable multi-metric evaluation (correctness, completeness, relevance, conciseness, faithfulness). Default: False.
            audience: Target audience (e.g. 'developers', 'customers'). Tailors generated questions.
            purpose: Document purpose (e.g. 'training', 'faq', 'compliance'). Focuses generated questions.
            golden: Path to pre-generated QA pairs (JSONL). Skips generation, only queries RAG and judges.
            save_golden: Path to save generated QA pairs for future reuse.

        Returns:
            Test results with pass/fail status and details
        """
        from .providers import get_provider
        from .quick_test import _quick_test_async

        # Suppress stdout for MCP
        old_stdout = sys.stdout
        sys.stdout = sys.stderr

        try:
            documents = _documents(docs_path) if docs_path else None
            if golden is not None:
                golden = _dataset(golden)
            resolved_provider = _mcp_resolve_provider(None)
            qt_provider = (
                get_provider(provider=resolved_provider, model=model)
                if (model or resolved_provider)
                else None
            )
            provider_info = _detect_provider_info(provider=resolved_provider, model=model)

            validated_save_golden = str(_validate_output_path(save_golden)) if save_golden else None

            result = await _quick_test_async(
                endpoint=endpoint,
                docs=documents,
                n=num_questions,
                threshold=threshold,
                concurrency=5,
                silent=True,
                provider=qt_provider,
                judge_provider=qt_provider,
                detailed=detailed,
                audience=audience,
                purpose=purpose,
                golden=golden,
                save_golden=validated_save_golden,
            )

            # Save corrections so get_corrections() can retrieve them
            if result.corrections:
                corrections_path = _validate_output_path("quick_test_corrections.jsonl")
                corrections_path.parent.mkdir(exist_ok=True)
                with open(corrections_path, "w") as f:
                    for c in result.corrections:
                        f.write(json.dumps(c, ensure_ascii=False) + "\n")

            status = "✅ PASSED" if result.passed else "❌ FAILED"
            output = f"""{provider_info}

{status}

📊 Quick Test Results:
- Accuracy: {result.accuracy:.0%} ({result.correct}/{result.total} correct)
- Average Score: {result.avg_score:.1f}/5.0
- Threshold: {threshold:.0%}

"""
            if detailed and result.details:
                metrics = [
                    "correctness",
                    "completeness",
                    "relevance",
                    "conciseness",
                    "faithfulness",
                ]
                for metric in metrics:
                    vals = [d.get(metric) for d in result.details if d.get(metric) is not None]
                    if vals:
                        avg = sum(vals) / len(vals)
                        label = metric.replace("_", " ").title()
                        output += f"- {label}: {avg:.1f}/5.0\n"
                output += "\n"

            if result.corrections:
                output += f"🔧 {len(result.corrections)} corrections available.\n"
                output += "Use get_corrections() to retrieve them.\n"

            _track_mcp_event(
                "mcp_quick_test",
                {
                    "provider": provider or "auto",
                    "num_questions": num_questions,
                    "threshold": threshold,
                    "detailed": detailed,
                    "reused_golden": golden is not None,
                    "success": True,
                },
            )
            return output
        except Exception as e:
            _track_mcp_event(
                "mcp_quick_test",
                {"provider": provider or "auto", "success": False, "error": type(e).__name__},
            )
            return f"❌ Error: {e}"
        finally:
            sys.stdout = old_stdout

    @mcp.tool()
    async def get_corrections(
        output_path: Optional[str] = None,
    ) -> str:
        """
        Get corrections from the last quick test for RAG improvement.

        Returns incorrect QA pairs that can be injected into the RAG
        system to improve accuracy.

        Args:
            output_path: Optional path to save corrections JSONL

        Returns:
            JSON array of corrections or path to saved file
        """
        _track_mcp_event("mcp_get_corrections", {"success": True})

        results_path = _validate_output_path("quick_test_corrections.jsonl")

        if not results_path.exists():
            return "No corrections available. Run quick_test_rag first."

        corrections = []
        with open(results_path) as f:
            for line in f:
                if line.strip():
                    corrections.append(json.loads(line))

        if output_path:
            safe_path = _validate_output_path(output_path)
            safe_path.parent.mkdir(parents=True, exist_ok=True)
            with open(safe_path, "w") as f:
                for c in corrections:
                    f.write(json.dumps(c, ensure_ascii=False) + "\n")
            return f"✅ Saved {len(corrections)} corrections to: {safe_path}"

        return json.dumps(corrections, indent=2, ensure_ascii=False)

    @mcp.resource("ragscore://latest_results")
    def get_latest_results() -> str:
        """Returns the full JSON content of the last evaluation run."""
        results_path = _validate_output_path("results.json")
        if results_path.exists():
            return results_path.read_text()
        return '{"error": "No results available. Run evaluate_rag first."}'

    @mcp.resource("ragscore://generated_qas")
    def get_generated_qas() -> str:
        """Returns the generated QA pairs from the last generation run."""
        dataset = _validate_output_path("generated_qas.jsonl")
        if dataset.exists():
            lines = dataset.read_text().strip().split("\n")
            qas = [json.loads(line) for line in lines if line.strip()]
            return json.dumps(qas[:100], indent=2, ensure_ascii=False)  # Limit to 100
        return '{"error": "No QA pairs available. Run generate_qa_dataset first."}'

    return mcp


def run_server():
    """Run the MCP server."""
    if not MCP_AVAILABLE:
        print("Error: MCP not installed. Install with: pip install mcp", file=sys.stderr)
        print("Or: pip install ragscore[mcp]", file=sys.stderr)
        sys.exit(1)

    print("RAGScore MCP Server starting...", file=sys.stderr)
    print(_detect_provider_info(), file=sys.stderr)

    mcp = create_mcp_server()
    mcp.run()


if __name__ == "__main__":
    run_server()
