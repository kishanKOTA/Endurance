import json
import textwrap

import pytest

from endurance.architecture import discover, select_crew
from endurance.architecture.discovery import PROJECT_NODE_ID, UNKNOWN_LLM_NODE_ID
from endurance.architecture.graph import ArchitectureGraph
from endurance.core.contracts import EdgeKind, NodeKind, Provenance

OBS, INF = Provenance.OBSERVED, Provenance.INFERRED


def make_repo(root, files: dict[str, str]):
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return root


RAG_APP = {
    "app/__init__.py": "",
    "app/main.py": """
        from fastapi import FastAPI, Depends
        from app.llm import ask

        app = FastAPI()

        def get_current_user():
            ...

        @app.post("/chat")
        def chat(q: str, user=Depends(get_current_user)):
            return ask(q)

        @app.get("/health")
        def health():
            return {"ok": True}
    """,
    "app/llm.py": """
        from openai import OpenAI

        client = OpenAI()

        def ask(q):
            return client.chat.completions.create(model="m", messages=[{"role": "user", "content": q}])
    """,
}


@pytest.fixture
def rag(tmp_path):
    return discover(make_repo(tmp_path, RAG_APP))


def _endpoint(result, method, path):
    matches = [n for n in result.graph.nodes(NodeKind.API_ENDPOINT) if n.name == f"{method} {path}"]
    assert len(matches) == 1, [n.name for n in result.graph.nodes(NodeKind.API_ENDPOINT)]
    return matches[0]


# --------------------------------------------------------------------------- required scenarios


def test_endpoint_reaches_openai_through_helper_as_inferred_path(rag):
    g = rag.graph
    ep = _endpoint(rag, "POST", "/chat")
    assert ep.provenance is OBS
    assert ep.attributes["framework"] == "fastapi"

    # endpoint -> handler is observed (decorator), handler -> helper is inferred (name resolution),
    # helper -> OpenAI is observed (unambiguous call shape + import in that module).
    assert g.edge(ep.id, "fn:app.main.chat", EdgeKind.INVOKES).provenance is OBS
    assert g.edge("fn:app.main.chat", "fn:app.llm.ask", EdgeKind.INVOKES).provenance is INF
    llm_edge = g.edge("fn:app.llm.ask", "llm:openai", EdgeKind.INVOKES)
    assert llm_edge.provenance is OBS
    assert llm_edge.attributes["shape"] == "chat.completions.create"
    assert llm_edge.attributes["call_sites"] == ["app/llm.py:6"]

    assert [n.id for n in g.reachable(ep.id, NodeKind.LANGUAGE_MODEL)] == ["llm:openai"]
    assert g.path_provenance(ep.id, "llm:openai") is INF
    # The health endpoint does not reach the model.
    assert g.path_provenance(_endpoint(rag, "GET", "/health").id, "llm:openai") is None
    assert rag.unknowns_of("unidentified_provider") == []


def test_unidentified_provider(tmp_path):
    r = discover(make_repo(tmp_path, {
        "svc.py": """
            def summarize(client, text):
                return client.messages.create(model="m", max_tokens=10, messages=[])
        """,
    }))
    node = r.graph.node(UNKNOWN_LLM_NODE_ID)
    assert node.provenance is INF and node.kind is NodeKind.LANGUAGE_MODEL
    assert r.graph.edge("fn:svc.summarize", UNKNOWN_LLM_NODE_ID, EdgeKind.INVOKES).provenance is INF
    [u] = r.unknowns_of("unidentified_provider")
    assert (u.path, u.line, u.subject) == ("svc.py", 2, "client.messages.create")
    assert "messages.create" in u.detail
    assert not r.graph.has_node("llm:anthropic")


def test_auth_signal(rag):
    chat = _endpoint(rag, "POST", "/chat")
    assert chat.attributes["auth_signal"] == "detected"
    assert chat.attributes["auth_evidence"] == ["param:get_current_user"]
    health = _endpoint(rag, "GET", "/health")
    assert health.attributes["auth_signal"] == "not_detected"
    assert health.attributes["auth_evidence"] == []
    assert health.attributes["rate_limit_signal"] == "not_detected"


def test_typescript_inventoried_but_not_parsed(tmp_path):
    r = discover(make_repo(tmp_path, {
        "web/index.ts": "import OpenAI from 'openai';\nexport const x = 1;\n",
        "web/App.tsx": "export default function App() { return null }\n",
        "main.py": "print('hi')\n",
    }))
    assert r.languages["typescript"] == 2
    assert "typescript" not in r.parsed_languages
    [u] = r.unknowns_of("unparsed_language")
    assert u.subject == "typescript"
    assert "2 typescript file(s) inventoried but not parsed" in u.detail
    # Nothing inside the TS files is turned into graph facts.
    assert not any(n.location and n.location.path.endswith((".ts", ".tsx")) for n in r.graph.nodes())
    assert not r.graph.has_node("llm:openai")


def test_syntax_error_is_recorded_not_raised(tmp_path):
    r = discover(make_repo(tmp_path, {
        "bad.py": "def broken(:\n    pass\n",
        "good.py": "def ok():\n    return 1\n",
    }))
    [u] = r.unknowns_of("syntax_error")
    assert (u.path, u.line) == ("bad.py", 1)
    assert r.graph.node("mod:bad").attributes["parsed"] is False
    assert r.graph.has_node("fn:good.ok")  # the rest of the repo is still analysed


# --------------------------------------------------------------------------- more Python behaviour


def test_provider_shape_collision_is_not_flagged(tmp_path):
    r = discover(make_repo(tmp_path, {
        "sms.py": """
            from twilio.rest import Client
            def send(c):
                return c.messages.create(to="+1", body="hi")
        """,
    }))
    assert r.unknowns_of("unidentified_provider") == []
    assert not r.graph.has_node(UNKNOWN_LLM_NODE_ID)


def test_anthropic_and_gemini_and_embeddings_and_db(tmp_path):
    r = discover(make_repo(tmp_path, {
        "a.py": """
            import anthropic
            def claude(c):
                return c.messages.create(model="m", max_tokens=1, messages=[])
        """,
        "g.py": """
            from google import genai
            def gem(model):
                return model.generate_content("hi")
        """,
        "e.py": """
            import openai
            import psycopg2
            def embed(c, cur, text):
                vec = c.embeddings.create(model="m", input=text)
                cur.execute("SELECT 1")
                return vec
        """,
    }))
    g = r.graph
    assert g.edge("fn:a.claude", "llm:anthropic", EdgeKind.INVOKES).provenance is OBS
    assert g.edge("fn:g.gem", "llm:google", EdgeKind.INVOKES).provenance is OBS
    assert g.node("embedding:openai").kind is NodeKind.EMBEDDING_MODEL
    assert g.edge("fn:e.embed", "embedding:openai", EdgeKind.INVOKES).provenance is OBS
    db_edge = g.edge("fn:e.embed", "db:postgresql", EdgeKind.QUERIES)
    assert db_edge.provenance is INF  # `execute` is a generic name: attribution is inferred
    assert g.node("db:postgresql").kind is NodeKind.DATABASE


def test_router_prefix_flask_and_rate_limit(tmp_path):
    r = discover(make_repo(tmp_path, {
        "api.py": """
            from fastapi import APIRouter, Depends, Security
            from slowapi import Limiter
            limiter = Limiter(key_func=None)
            router = APIRouter(prefix="/v1", dependencies=[Depends(verify_api_key)])

            @router.get("/items")
            @limiter.limit("5/minute")
            def items():
                return []

            @router.api_route("/bulk", methods=["PUT", "PATCH"])
            def bulk(creds=Security(scheme)):
                return []
        """,
        "web.py": """
            from flask import Flask
            from flask_login import login_required
            app = Flask(__name__)

            @app.route("/admin", methods=["GET", "POST"])
            @login_required
            def admin():
                return "ok"

            @app.route("/public")
            def public():
                return "ok"
        """,
    }))
    items = _endpoint(r, "GET", "/v1/items")
    assert items.attributes["auth_evidence"] == ["router:verify_api_key"]
    assert items.attributes["rate_limit_signal"] == "detected"
    assert items.attributes["rate_limit_evidence"] == ["decorator:limiter.limit"]
    for m in ("PUT", "PATCH"):
        bulk = _endpoint(r, m, "/v1/bulk")
        assert "param:Security:scheme" in bulk.attributes["auth_evidence"]
    for m in ("GET", "POST"):
        admin = _endpoint(r, m, "/admin")
        assert admin.attributes["framework"] == "flask"
        assert admin.attributes["auth_evidence"] == ["decorator:login_required"]
    assert _endpoint(r, "GET", "/public").attributes["auth_signal"] == "not_detected"


def test_session_annotation_is_not_an_auth_signal(tmp_path):
    r = discover(make_repo(tmp_path, {
        "api.py": """
            from fastapi import FastAPI, Depends
            from sqlalchemy.orm import Session
            app = FastAPI()
            @app.get("/rows")
            def rows(db: Session = Depends(get_db)):
                return []
        """,
    }))
    assert _endpoint(r, "GET", "/rows").attributes["auth_signal"] == "not_detected"


def test_local_resolution_variants(tmp_path):
    r = discover(make_repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/util.py": "def helper():\n    return 1\n",
        "pkg/svc.py": """
            import pkg.util
            from . import util as u
            from .util import helper as h

            class S:
                def run(self):
                    return self.step()
                def step(self):
                    return pkg.util.helper() + u.helper() + h()
        """,
    }))
    g = r.graph
    assert g.edge("fn:pkg.svc.S.run", "fn:pkg.svc.S.step", EdgeKind.INVOKES).provenance is INF
    e = g.edge("fn:pkg.svc.S.step", "fn:pkg.util.helper", EdgeKind.INVOKES)
    assert e.provenance is INF and len(e.attributes["call_sites"]) == 1  # one line, three call styles
    # Relative imports are local, never third-party packages.
    assert not any(n.id.startswith("pkg:python:pkg") for n in g.nodes(NodeKind.PACKAGE))


def test_no_code_is_executed(tmp_path):
    marker = tmp_path / "pwned"
    make_repo(tmp_path, {
        "evil.py": f"open({str(marker)!r}, 'w').write('x')\n",
        "setup.py": f"open({str(marker)!r}, 'w').write('x')\n",
    })
    discover(tmp_path)
    assert not marker.exists()


# --------------------------------------------------------------------------- manifests


def test_manifests(tmp_path):
    r = discover(make_repo(tmp_path, {
        "pyproject.toml": """
            [project]
            name = "x"
            dependencies = ["FastAPI>=0.110", "openai[datalib]==1.2; python_version>'3.9'"]
            [project.optional-dependencies]
            dev = ["pytest"]
        """,
        "requirements.txt": "# comment\n-r base.txt\npsycopg2-binary==2.9\ngit+https://x/y.git\nrequests @ https://x/r.whl\n",
        "package.json": json.dumps({"dependencies": {"react": "^18"}, "devDependencies": {"vite": "^5"}}),
        "Dockerfile": """
            FROM python:3.12-slim AS build
            RUN pip install x
            FROM gcr.io/distroless/python3 \\
                AS runtime
            COPY --from=build /app /app
            EXPOSE 8000
        """,
        "infra/main.tf": """
            provider "aws" {}
            resource "aws_db_instance" "main" {
              engine = "postgres"
            }
            # resource "aws_s3_bucket" "commented_out" {}
            resource "aws_iam_role" "app" {}
            module "vpc" {
              source = "x"
            }
        """,
    }))
    g = r.graph
    fastapi = g.node("pkg:python:fastapi")
    assert fastapi.attributes["declared_in"] == {"pyproject.toml": ">=0.110"}
    assert fastapi.attributes["category"] == "web_framework"
    assert g.node("pkg:python:openai").attributes["declared_in"]["pyproject.toml"] == "==1.2"
    assert g.node("pkg:python:pytest").attributes["dev_only"] is True
    assert g.node("pkg:python:psycopg2").attributes["declared_in"] == {"requirements.txt": "==2.9"}
    assert g.has_node("pkg:python:requests")
    assert g.edge(PROJECT_NODE_ID, "pkg:npm:react", EdgeKind.DEPENDS_ON).provenance is OBS
    assert g.node("pkg:npm:vite").attributes["dev_only"] is True

    c = g.node("container:Dockerfile")
    assert c.attributes["base_images"] == ["python:3.12-slim", "gcr.io/distroless/python3"]
    assert c.attributes["exposed_ports"] == ["8000"]
    assert c.attributes["runs_as_root"] is True

    db = g.node("cloud:aws_db_instance.main")
    assert db.kind is NodeKind.DATABASE and db.location.line == 2
    assert g.node("cloud:aws_iam_role.app").attributes["iam"] is True
    assert not g.has_node("cloud:aws_s3_bucket.commented_out")
    assert [u.subject for u in r.unknowns_of("unexpanded_module")] == ["vpc"]


def test_bad_manifests_are_unknowns(tmp_path):
    r = discover(make_repo(tmp_path, {"pyproject.toml": "[project\n", "package.json": "{not json"}))
    assert {u.path for u in r.unknowns_of("manifest_error")} == {"pyproject.toml", "package.json"}


def test_discovery_dict_is_json_and_graph_round_trips(rag):
    data = json.loads(json.dumps(rag.to_dict()))
    assert ArchitectureGraph.from_dict(data["graph"]) == rag.graph
    assert data["summary"]["nodes"] == len(rag.graph)


# --------------------------------------------------------------------------- crew


def test_crew_for_ai_backend(tmp_path):
    files = dict(RAG_APP)
    files["Dockerfile"] = "FROM python:3.12\nUSER app\n"
    r = discover(make_repo(tmp_path, files))
    crew = {c.name: c for c in select_crew(r.graph, r.languages)}
    assert list(crew) == ["atlas", "sentinel", "kepler", "nova", "vector", "nimbus", "patch", "apollo"]
    assert "OpenAI" in crew["nova"].reason
    assert "OpenAI" in crew["kepler"].reason
    assert "2 API endpoint(s)" in crew["vector"].reason
    assert {n for n, c in crew.items() if c.implemented} == {"atlas", "sentinel", "kepler", "apollo"}
    assert all(c.reason for c in crew.values())


def test_crew_for_minimal_and_specialist_repos(tmp_path):
    plain = discover(make_repo(tmp_path / "plain", {"cli.py": "print(1)\n"}))
    assert [c.name for c in select_crew(plain.graph, plain.languages)] == ["atlas", "sentinel", "patch", "apollo"]

    special = discover(make_repo(tmp_path / "special", {
        "train.py": "import torch\nimport pyspark\n",
        "contracts/Token.sol": "pragma solidity ^0.8.0;\n",
        "ios/App.swift": "import SwiftUI\n",
    }))
    names = [c.name for c in select_crew(special.graph, special.languages)]
    for expected in ("helios", "orbit", "luna", "chain"):
        assert expected in names
