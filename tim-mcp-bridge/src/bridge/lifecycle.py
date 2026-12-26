"""Application lifecycle helpers: toolchains, scaffolds and dependencies.

This module only *plans* installations and scaffolds. It never installs system
packages, never runs a shell, never fabricates versions and never weakens the
workspace policy. Dependency preparation executes only an approved, persisted
plan, requires explicit network authorization for download steps, filters
secret environment variables and keeps project/package caches scoped.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping

from .adapters import AdapterRegistry
from .permissions import is_secret_env_key
from .sandbox import SandboxError, prepare_command, sandbox_status
from .workspace import BridgeError, utc_now

MAX_PLAN_FILES = 200
MAX_STEP_SECONDS = 300
MAX_OUTPUT_CHARS = 20_000

SCAFFOLD_KINDS = (
    "python-cli",
    "python-lib",
    "react-ts",
    "rust-bin",
    "cmake-c",
    "electron",
    "tauri",
    "flutter",
)

_SCAFFOLD_TOOLCHAINS: dict[str, tuple[str, ...]] = {
    "python-cli": ("python3",),
    "python-lib": ("python3",),
    "react-ts": ("node", "npm"),
    "rust-bin": ("cargo", "rustc"),
    "cmake-c": ("cmake", "gcc", "make"),
    "electron": ("node", "npm"),
    "tauri": ("cargo", "rustc", "node", "npm"),
    "flutter": ("flutter", "dart"),
}

_SCAFFOLD_VERIFIED = {"python-cli", "python-lib", "react-ts", "rust-bin", "cmake-c"}

_COMPILER_NAMES = {
    "python",
    "python3",
    "node",
    "dart",
    "flutter",
    "cargo",
    "rustc",
    "go",
    "gcc",
    "g++",
    "clang",
    "javac",
    "java",
    "kotlinc",
    "scala",
    "dotnet",
    "php",
    "ruby",
    "perl",
    "lua",
    "swift",
    "ghc",
    "elixir",
    "erl",
}

_TOOL_NAMES = {
    "npm",
    "pnpm",
    "yarn",
    "bun",
    "cargo-clippy",
    "rustfmt",
    "cmake",
    "ninja",
    "make",
    "meson",
    "mvn",
    "gradle",
    "sbt",
    "composer",
    "bundle",
    "tsc",
    "pytest",
    "ruff",
    "mypy",
    "pyright",
    "msbuild",
    "flutter",
    "dart",
}

_INSTALL_PACKAGES: dict[str, dict[str, Any]] = {
    "python": {
        "apt": ["python3", "python3-venv"],
        "dnf": ["python3"],
        "pacman": ["python"],
        "brew": ["python@3"],
        "source": "https://www.python.org/downloads/",
        "effects": "Installs the Python interpreter and standard venv support.",
    },
    "python3": {
        "apt": ["python3", "python3-venv"],
        "dnf": ["python3"],
        "pacman": ["python"],
        "brew": ["python@3"],
        "source": "https://www.python.org/downloads/",
        "effects": "Installs the Python interpreter and standard venv support.",
    },
    "pip": {
        "apt": ["python3-pip"],
        "dnf": ["python3-pip"],
        "pacman": ["python-pip"],
        "brew": ["python@3"],
        "source": "https://pip.pypa.io/en/stable/installation/",
        "effects": "Installs pip for the selected Python interpreter.",
    },
    "pytest": {
        "pip": ["pytest"],
        "source": "https://pypi.org/project/pytest/",
        "effects": "Installs pytest into the chosen project Python environment.",
    },
    "ruff": {
        "pip": ["ruff"],
        "source": "https://pypi.org/project/ruff/",
        "effects": "Installs ruff into the chosen project Python environment.",
    },
    "mypy": {
        "pip": ["mypy"],
        "source": "https://pypi.org/project/mypy/",
        "effects": "Installs mypy into the chosen project Python environment.",
    },
    "node": {
        "apt": ["nodejs", "npm"],
        "dnf": ["nodejs", "npm"],
        "pacman": ["nodejs", "npm"],
        "brew": ["node"],
        "source": "https://nodejs.org/en/download",
        "effects": "Installs the Node.js runtime and npm package manager.",
    },
    "npm": {
        "apt": ["nodejs", "npm"],
        "dnf": ["nodejs", "npm"],
        "pacman": ["nodejs", "npm"],
        "brew": ["node"],
        "source": "https://nodejs.org/en/download",
        "effects": "Installs npm together with Node.js.",
    },
    "pnpm": {
        "npm": ["pnpm"],
        "source": "https://pnpm.io/installation",
        "effects": "Installs the pnpm package manager.",
    },
    "yarn": {
        "npm": ["yarn"],
        "source": "https://classic.yarnpkg.com/en/docs/install",
        "effects": "Installs the Yarn package manager.",
    },
    "bun": {
        "source": "https://bun.sh/docs/installation",
        "effects": "Installs the Bun runtime and package manager.",
    },
    "cargo": {
        "apt": ["cargo", "rustc"],
        "dnf": ["cargo", "rustc"],
        "pacman": ["rust"],
        "brew": ["rust"],
        "source": "https://rustup.rs/",
        "effects": "Installs the Rust toolchain and Cargo.",
    },
    "rustc": {
        "apt": ["cargo", "rustc"],
        "dnf": ["cargo", "rustc"],
        "pacman": ["rust"],
        "brew": ["rust"],
        "source": "https://rustup.rs/",
        "effects": "Installs the Rust compiler and Cargo.",
    },
    "cargo-clippy": {
        "rustup": ["clippy"],
        "source": "https://rustup.rs/",
        "effects": "Installs the Clippy lint component for Rust.",
    },
    "rustfmt": {
        "rustup": ["rustfmt"],
        "source": "https://rustup.rs/",
        "effects": "Installs the Rust formatter component.",
    },
    "go": {
        "apt": ["golang-go"],
        "dnf": ["golang"],
        "pacman": ["go"],
        "brew": ["go"],
        "source": "https://go.dev/dl/",
        "effects": "Installs the Go toolchain.",
    },
    "gcc": {
        "apt": ["build-essential"],
        "dnf": ["gcc", "gcc-c++", "make"],
        "pacman": ["base-devel"],
        "brew": ["gcc"],
        "source": "https://gcc.gnu.org/",
        "effects": "Installs the GNU C compiler and common build tools.",
    },
    "g++": {
        "apt": ["build-essential"],
        "dnf": ["gcc-c++"],
        "pacman": ["gcc"],
        "brew": ["gcc"],
        "source": "https://gcc.gnu.org/",
        "effects": "Installs the GNU C++ compiler.",
    },
    "clang": {
        "apt": ["clang"],
        "dnf": ["clang"],
        "pacman": ["clang"],
        "brew": ["llvm"],
        "source": "https://llvm.org/",
        "effects": "Installs the Clang compiler.",
    },
    "cmake": {
        "apt": ["cmake"],
        "dnf": ["cmake"],
        "pacman": ["cmake"],
        "brew": ["cmake"],
        "source": "https://cmake.org/install/",
        "effects": "Installs the CMake build system generator.",
    },
    "ninja": {
        "apt": ["ninja-build"],
        "dnf": ["ninja-build"],
        "pacman": ["ninja"],
        "brew": ["ninja"],
        "source": "https://ninja-build.org/",
        "effects": "Installs the Ninja build tool.",
    },
    "make": {
        "apt": ["make"],
        "dnf": ["make"],
        "pacman": ["make"],
        "brew": ["make"],
        "source": "https://www.gnu.org/software/make/",
        "effects": "Installs GNU Make.",
    },
    "meson": {
        "apt": ["meson"],
        "dnf": ["meson"],
        "pacman": ["meson"],
        "brew": ["meson"],
        "pip": ["meson"],
        "source": "https://mesonbuild.com/",
        "effects": "Installs the Meson build system.",
    },
    "java": {
        "apt": ["default-jdk"],
        "dnf": ["java-17-openjdk-devel"],
        "pacman": ["jdk-openjdk"],
        "brew": ["openjdk"],
        "source": "https://adoptium.net/",
        "effects": "Installs a Java runtime and development kit.",
    },
    "javac": {
        "apt": ["default-jdk"],
        "dnf": ["java-17-openjdk-devel"],
        "pacman": ["jdk-openjdk"],
        "brew": ["openjdk"],
        "source": "https://adoptium.net/",
        "effects": "Installs a Java runtime and development kit.",
    },
    "mvn": {
        "apt": ["maven"],
        "dnf": ["maven"],
        "pacman": ["maven"],
        "brew": ["maven"],
        "source": "https://maven.apache.org/download.cgi",
        "effects": "Installs Apache Maven.",
    },
    "gradle": {
        "apt": ["gradle"],
        "dnf": ["gradle"],
        "pacman": ["gradle"],
        "brew": ["gradle"],
        "source": "https://gradle.org/install/",
        "effects": "Installs Gradle.",
    },
    "dotnet": {
        "apt": ["dotnet-sdk-8.0"],
        "dnf": ["dotnet-sdk-8.0"],
        "pacman": ["dotnet-sdk"],
        "brew": ["dotnet-sdk"],
        "source": "https://dotnet.microsoft.com/download",
        "effects": "Installs the .NET SDK.",
    },
    "dart": {
        "source": "https://dart.dev/get-dart",
        "effects": "Installs the Dart SDK.",
    },
    "flutter": {
        "source": "https://docs.flutter.dev/get-started/install",
        "effects": "Installs the Flutter SDK and bundled Dart SDK.",
    },
    "php": {
        "apt": ["php-cli"],
        "dnf": ["php-cli"],
        "pacman": ["php"],
        "brew": ["php"],
        "source": "https://www.php.net/downloads",
        "effects": "Installs the PHP CLI.",
    },
    "composer": {
        "apt": ["composer"],
        "dnf": ["composer"],
        "pacman": ["composer"],
        "brew": ["composer"],
        "source": "https://getcomposer.org/download/",
        "effects": "Installs the Composer dependency manager.",
    },
    "ruby": {
        "apt": ["ruby"],
        "dnf": ["ruby"],
        "pacman": ["ruby"],
        "brew": ["ruby"],
        "source": "https://www.ruby-lang.org/en/downloads/",
        "effects": "Installs the Ruby interpreter.",
    },
    "bundle": {
        "apt": ["ruby-bundler"],
        "dnf": ["rubygem-bundler"],
        "pacman": ["ruby-bundler"],
        "brew": ["ruby"],
        "source": "https://bundler.io/",
        "effects": "Installs Bundler for Ruby projects.",
    },
    "perl": {
        "apt": ["perl"],
        "dnf": ["perl"],
        "pacman": ["perl"],
        "brew": ["perl"],
        "source": "https://www.perl.org/get.html",
        "effects": "Installs Perl.",
    },
}


def _package_manager() -> dict[str, Any] | None:
    for manager, binary in (
        ("apt", "apt-get"),
        ("dnf", "dnf"),
        ("pacman", "pacman"),
        ("brew", "brew"),
    ):
        found = shutil.which(binary)
        if found:
            return {"id": manager, "binary": found, "requires_admin": manager != "brew"}
    return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _safe_name(raw: str | None, fallback: str) -> tuple[str, str]:
    """Return (display_name, identifier) safe for file content and paths."""
    text = str(raw or fallback or "app").strip()
    text = re.sub(r"[^A-Za-z0-9_. -]+", "-", text).strip("- .") or "app"
    display = text[:64]
    ident = re.sub(r"[^A-Za-z0-9_]+", "_", display.replace("-", "_")).strip("_").lower()
    if not ident or ident[0].isdigit():
        ident = f"app_{ident}" if ident else "app"
    return display, ident[:48]


def _scaffold_files(kind: str, project_name: str | None, fallback: str) -> dict[str, str]:
    display, ident = _safe_name(project_name, fallback)
    if kind == "python-cli":
        pkg = ident
        return {
            "pyproject.toml": (
                "[build-system]\n"
                "requires = [\"setuptools>=61\"]\n"
                "build-backend = \"setuptools.build_meta\"\n\n"
                "[project]\n"
                f"name = \"{display}\"\n"
                "version = \"0.1.0\"\n"
                "requires-python = \">=3.10\"\n\n"
                "[project.scripts]\n"
                f"{ident} = \"{pkg}.__main__:main\"\n"
            ),
            f"src/{pkg}/__init__.py": f'"""Scaffold package for {display}."""\n\n__version__ = "0.1.0"\n',
            f"src/{pkg}/__main__.py": (
                "from __future__ import annotations\n\n\n"
                "def main() -> int:\n"
                f"    print(\"hello from {display}\")\n"
                "    return 0\n\n\n"
                "if __name__ == \"__main__\":\n"
                "    raise SystemExit(main())\n"
            ),
            "tests/test_cli.py": (
                "from pathlib import Path\n\n"
                "def test_project_exists() -> None:\n"
                "    assert Path(__file__).resolve().parents[1].is_dir()\n"
            ),
            "README.md": f"# {display}\n\nPython CLI scaffold generated by Tim's MCP Bridge.\n",
            ".gitignore": "__pycache__/\n*.pyc\n.venv/\ndist/\nbuild/\n",
        }
    if kind == "python-lib":
        pkg = ident
        return {
            "pyproject.toml": (
                "[build-system]\n"
                "requires = [\"setuptools>=61\"]\n"
                "build-backend = \"setuptools.build_meta\"\n\n"
                "[project]\n"
                f"name = \"{display}\"\n"
                "version = \"0.1.0\"\n"
                "requires-python = \">=3.10\"\n"
            ),
            f"src/{pkg}/__init__.py": (
                f'"""Library package for {display}."""\n\n'
                "def add(left: int, right: int) -> int:\n"
                "    return left + right\n"
            ),
            "tests/test_lib.py": (
                f"from {pkg} import add\n\n"
                "def test_add() -> None:\n"
                "    assert add(1, 2) == 3\n"
            ),
            "README.md": f"# {display}\n\nPython library scaffold generated by Tim's MCP Bridge.\n",
            ".gitignore": "__pycache__/\n*.pyc\n.venv/\ndist/\nbuild/\n",
        }
    if kind == "react-ts":
        return {
            "package.json": json.dumps(
                {
                    "name": ident.replace("_", "-"),
                    "private": True,
                    "version": "0.1.0",
                    "type": "module",
                    "scripts": {
                        "dev": "vite",
                        "build": "tsc -b && vite build",
                        "preview": "vite preview",
                    },
                    "dependencies": {"react": "^18.3.1", "react-dom": "^18.3.1"},
                    "devDependencies": {
                        "@types/react": "^18.3.1",
                        "@types/react-dom": "^18.3.1",
                        "@vitejs/plugin-react": "^4.3.1",
                        "typescript": "^5.5.0",
                        "vite": "^5.4.0",
                    },
                },
                indent=2,
            )
            + "\n",
            "index.html": (
                "<!doctype html>\n<html lang=\"en\">\n<head>\n"
                "  <meta charset=\"UTF-8\" />\n"
                "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\" />\n"
                f"  <title>{display}</title>\n</head>\n<body>\n"
                "  <div id=\"root\"></div>\n"
                "  <script type=\"module\" src=\"/src/main.tsx\"></script>\n"
                "</body>\n</html>\n"
            ),
            "tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "target": "ES2020",
                        "useDefineForClassFields": True,
                        "lib": ["ES2020", "DOM", "DOM.Iterable"],
                        "allowJs": False,
                        "skipLibCheck": True,
                        "esModuleInterop": True,
                        "strict": True,
                        "module": "ESNext",
                        "moduleResolution": "Bundler",
                        "resolveJsonModule": True,
                        "isolatedModules": True,
                        "noEmit": True,
                        "jsx": "react-jsx",
                    },
                    "include": ["src"],
                },
                indent=2,
            )
            + "\n",
            "vite.config.ts": (
                "import { defineConfig } from 'vite';\n"
                "import react from '@vitejs/plugin-react';\n\n"
                "export default defineConfig({ plugins: [react()] });\n"
            ),
            "src/main.tsx": (
                "import React from 'react';\n"
                "import ReactDOM from 'react-dom/client';\n"
                "import App from './App';\n"
                "import './styles.css';\n\n"
                "ReactDOM.createRoot(document.getElementById('root')!).render(\n"
                "  <React.StrictMode><App /></React.StrictMode>,\n"
                ");\n"
            ),
            "src/App.tsx": (
                "export default function App() {\n"
                "  return (\n"
                "    <main>\n"
                f"      <h1>{display}</h1>\n"
                "      <p>React + TypeScript scaffold.</p>\n"
                "    </main>\n"
                "  );\n"
                "}\n"
            ),
            "src/styles.css": "body { font-family: system-ui, sans-serif; margin: 2rem; }\n",
            "README.md": f"# {display}\n\nReact + TypeScript (Vite) scaffold.\n",
            ".gitignore": "node_modules/\ndist/\n",
        }
    if kind == "rust-bin":
        return {
            "Cargo.toml": (
                "[package]\n"
                f"name = \"{ident.replace('_', '-')}\"\n"
                "version = \"0.1.0\"\n"
                "edition = \"2021\"\n\n"
                "[dependencies]\n"
            ),
            "src/main.rs": (
                "fn main() {\n"
                f"    println!(\"hello from {display}\");\n"
                "}\n"
            ),
            "README.md": f"# {display}\n\nRust binary scaffold.\n",
            ".gitignore": "target/\n",
        }
    if kind == "cmake-c":
        return {
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.16)\n"
                f"project({ident.replace('_', '-')} C)\n"
                "set(CMAKE_C_STANDARD 11)\n"
                "add_executable(app src/main.c)\n"
                "target_include_directories(app PRIVATE include)\n"
            ),
            "include/app.h": "#ifndef APP_H\n#define APP_H\n\nconst char *app_greeting(void);\n\n#endif\n",
            "src/main.c": (
                "#include <stdio.h>\n#include \"app.h\"\n\n"
                "const char *app_greeting(void) { return \"" + display + " ok\"; }\n\n"
                "int main(void) {\n"
                "    puts(app_greeting());\n"
                "    return 0;\n"
                "}\n"
            ),
            "README.md": f"# {display}\n\nCMake C scaffold.\n",
            ".gitignore": "build/\n",
        }
    if kind == "electron":
        return {
            "package.json": json.dumps(
                {
                    "name": ident.replace("_", "-"),
                    "version": "0.1.0",
                    "private": True,
                    "main": "src/main.js",
                    "scripts": {"start": "electron ."},
                    "devDependencies": {"electron": "^31.0.0"},
                },
                indent=2,
            )
            + "\n",
            "src/main.js": (
                "const { app, BrowserWindow } = require('electron');\n"
                "const path = require('path');\n\n"
                "function createWindow() {\n"
                "  const win = new BrowserWindow({ width: 900, height: 600 });\n"
                "  win.loadFile(path.join(__dirname, 'index.html'));\n"
                "}\n\n"
                "app.whenReady().then(createWindow);\n"
            ),
            "src/preload.js": "// Preload script: keep Node integration disabled by default.\n",
            "src/index.html": (
                "<!doctype html>\n<html><head><meta charset=\"utf-8\">"
                f"<title>{display}</title></head>"
                "<body><h1>" + display + "</h1><script src=\"renderer.js\"></script></body></html>\n"
            ),
            "src/renderer.js": "console.log('renderer ready');\n",
            "README.md": f"# {display}\n\nElectron scaffold.\n",
            ".gitignore": "node_modules/\ndist/\n",
        }
    if kind == "tauri":
        crate = ident.replace("_", "-")
        return {
            "package.json": json.dumps(
                {
                    "name": crate,
                    "private": True,
                    "version": "0.1.0",
                    "scripts": {"tauri": "tauri"},
                    "devDependencies": {"@tauri-apps/cli": "^2.0.0"},
                },
                indent=2,
            )
            + "\n",
            "src-tauri/Cargo.toml": (
                "[package]\n"
                f"name = \"{crate}\"\n"
                "version = \"0.1.0\"\n"
                "edition = \"2021\"\n\n"
                "[build-dependencies]\n"
                "tauri-build = { version = \"2\", features = [] }\n\n"
                "[dependencies]\n"
                "tauri = { version = \"2\", features = [] }\n"
            ),
            "src-tauri/src/main.rs": (
                "#![cfg_attr(not(debug_assertions), windows_subsystem = \"windows\")]\n\n"
                "fn main() {\n"
                "    tauri::Builder::default()\n"
                "        .run(tauri::generate_context!())\n"
                "        .expect(\"error while running tauri application\");\n"
                "}\n"
            ),
            "src-tauri/tauri.conf.json": json.dumps(
                {
                    "productName": display,
                    "version": "0.1.0",
                    "identifier": f"com.example.{ident}",
                    "build": {"frontendDist": "../src"},
                    "app": {"windows": [{"title": display, "width": 900, "height": 600}]},
                },
                indent=2,
            )
            + "\n",
            "src/index.html": (
                "<!doctype html>\n<html><head><meta charset=\"utf-8\">"
                f"<title>{display}</title></head><body><h1>{display}</h1></body></html>\n"
            ),
            "README.md": f"# {display}\n\nTauri scaffold. Run the Tauri CLI after dependencies are installed.\n",
            ".gitignore": "node_modules/\nsrc-tauri/target/\ndist/\n",
        }
    if kind == "flutter":
        pkg = ident.replace("_", "_").lower()
        return {
            "pubspec.yaml": (
                f"name: {pkg}\n"
                "description: Flutter scaffold generated by Tim's MCP Bridge.\n"
                "publish_to: none\n"
                "version: 0.1.0+1\n\n"
                "environment:\n"
                "  sdk: '>=3.0.0 <4.0.0'\n\n"
                "dependencies:\n"
                "  flutter:\n"
                "    sdk: flutter\n\n"
                "dev_dependencies:\n"
                "  flutter_test:\n"
                "    sdk: flutter\n"
            ),
            "lib/main.dart": (
                "import 'package:flutter/material.dart';\n\n"
                "void main() => runApp(const MyApp());\n\n"
                "class MyApp extends StatelessWidget {\n"
                "  const MyApp({super.key});\n\n"
                "  @override\n"
                "  Widget build(BuildContext context) {\n"
                "    return const MaterialApp(\n"
                "      home: Scaffold(\n"
                f"        body: Center(child: Text('{display}')),\n"
                "      ),\n"
                "    );\n"
                "  }\n"
                "}\n"
            ),
            "test/widget_test.dart": (
                "import 'package:flutter_test/flutter_test.dart';\n"
                f"import 'package:{pkg}/main.dart';\n\n"
                "void main() {\n"
                "  testWidgets('renders app', (tester) async {\n"
                "    await tester.pumpWidget(const MyApp());\n"
                "    expect(find.textContaining(''), findsWidgets);\n"
                "  });\n"
                "}\n"
            ),
            "analysis_options.yaml": "include: package:flutter_lints/flutter.yaml\n",
            "README.md": f"# {display}\n\nFlutter scaffold.\n",
            ".gitignore": ".dart_tool/\nbuild/\n",
        }
    raise BridgeError(
        f"unsupported scaffold kind {kind!r}; supported: " + ", ".join(SCAFFOLD_KINDS),
        "UNSUPPORTED_SCAFFOLD",
    )


def _record_path(directory: Path, plan_id: str, pattern: str) -> Path:
    if not re.fullmatch(pattern, str(plan_id or "")):
        raise BridgeError("invalid plan_id", "INVALID_ARGUMENT")
    return directory / f"{plan_id}.json"


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    temp = path.with_name(f".{path.name}.{os.urandom(3).hex()}.tmp")
    fd: int | None = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BridgeError(f"cannot read plan: {type(exc).__name__}", "PLAN_NOT_FOUND") from exc
    if not isinstance(payload, dict):
        raise BridgeError("invalid plan record", "PLAN_NOT_FOUND")
    return payload


def _atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.urandom(4).hex()}.tmp")
    fd: int | None = None
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, mode)
        except OSError:
            pass
        os.replace(temp, path)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


class LifecycleService:
    """Toolchain inspection, deterministic scaffolds and dependency plans."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws

    # -- persistence ---------------------------------------------------------
    @property
    def _scaffold_dir(self) -> Path:
        return Path(self.ws.data) / "scaffold_plans"

    @property
    def _dependency_dir(self) -> Path:
        return Path(self.ws.data) / "dependency_plans"

    def _audit(self, tool: str, verdict: str, details: dict[str, Any] | None = None) -> None:
        self.ws._audit(tool, verdict, details)

    # -- toolchains ----------------------------------------------------------
    def _adapter_probe_entry(
        self, registry: AdapterRegistry, adapter: Any, project_dir: Path
    ) -> dict[str, Any]:
        try:
            toolchains = [item.to_dict() for item in adapter.probe(project_dir)]
        except Exception as exc:  # noqa: BLE001 - report probe failures honestly
            toolchains = []
            try:
                status = "probe_failed"
            except Exception:  # pragma: no cover
                status = "probe_failed"
            return {
                "id": adapter.id,
                "name": adapter.name,
                "status": "unavailable",
                "verification": {},
                "toolchains": [],
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "project": self.ws.relative(project_dir) if project_dir.is_relative_to(self.ws.root) else str(project_dir),
            }
        try:
            verification = adapter.verification_map(project_dir, None)
            status = adapter.overall_status(project_dir, None)
        except Exception as exc:  # noqa: BLE001
            verification = {
                eco: "implemented_unverified" for eco in getattr(adapter, "ecosystems", ())
            }
            status = "implemented_unverified"
        return {
            "id": adapter.id,
            "name": adapter.name,
            "ecosystems": list(getattr(adapter, "ecosystems", ())),
            "operations": list(getattr(adapter, "operations", ())),
            "status": status,
            "verification": verification,
            "toolchains": toolchains,
            "project": self.ws.relative(project_dir),
        }

    def _installation_plan(self, tool: str, required: bool) -> dict[str, Any]:
        key = tool.lower()
        info = _INSTALL_PACKAGES.get(key) or {
            "source": "https://www.google.com/search?q=" + key.replace(" ", "+") + "+install",
            "effects": f"Installs {tool} using its official distribution instructions.",
        }
        manager = _package_manager()
        packages: list[str] = []
        source_kind = "manual"
        command_plan: list[str] = []
        if manager is not None:
            manager_id = manager["id"]
            packages = list(info.get(manager_id) or [])
            if packages:
                source_kind = f"system-package-manager:{manager_id}"
                binary = manager["binary"]
                if manager_id == "apt":
                    command_plan = ["sudo", binary, "install", "-y", *packages]
                elif manager_id == "dnf":
                    command_plan = ["sudo", binary, "install", "-y", *packages]
                elif manager_id == "pacman":
                    command_plan = ["sudo", binary, "-S", "--needed", *packages]
                else:
                    command_plan = [binary, "install", *packages]
        if not packages and key in {"pip", "pytest", "ruff", "mypy", "meson"}:
            packages = list(info.get("pip") or [])
            if packages:
                source_kind = "python-package-index"
                command_plan = ["python3", "-m", "pip", "install", *packages]
        if not packages and key in {"pnpm", "yarn"}:
            packages = list(info.get("npm") or [])
            if packages:
                source_kind = "npm-registry"
                command_plan = ["npm", "install", "-g", *packages]
        if not packages and key in {"cargo-clippy", "rustfmt"}:
            packages = list(info.get("rustup") or [])
            if packages:
                source_kind = "rustup"
                command_plan = ["rustup", "component", "add", *packages]
        destination = (
            "/usr (system package paths)"
            if source_kind.startswith("system-package-manager")
            else "project-local environment or user toolchain directory"
            if source_kind in {"python-package-index", "npm-registry", "rustup"}
            else "official installer destination; choose during review"
        )
        requires_admin = source_kind.startswith("system-package-manager") and (
            manager is not None and bool(manager.get("requires_admin"))
        )
        requires_network = True
        return {
            "tool": tool,
            "required": bool(required),
            "packages": packages,
            "source": {
                "kind": source_kind,
                "official": info.get("source"),
                "planned_command": command_plan,
                "verified_available": bool(packages and manager is not None)
                or source_kind in {"rustup"},
            },
            "destination": destination,
            "effects": info.get("effects"),
            "requires_admin": bool(requires_admin),
            "requires_network": requires_network,
            "mutates_system": bool(requires_admin or source_kind.startswith("system")),
            "executed": False,
            "note": "Plan only. The bridge never runs installation commands without an explicit operator-authorized flow.",
        }

    def toolchain_report(self, project: str | None = None) -> dict[str, Any]:
        self.ws._require_live("ide_toolchains", write=False)
        root = self.ws.root
        registry = AdapterRegistry(root)
        project_dir = self.ws.resolve(project) if project else root
        if not project_dir.is_dir():
            raise BridgeError(
                f"not a directory: {self.ws.relative(project_dir)}",
                "NOT_A_DIRECTORY",
            )
        detected = registry.detect_projects()
        project_entries: list[dict[str, Any]] = []
        if project_dir == root:
            selected_projects = detected
            adapter_dirs: dict[str, Path] = {}
            for info in selected_projects:
                path = (root / info.path).resolve()
                for adapter_id in info.adapters:
                    adapter_dirs.setdefault(adapter_id, path)
            for adapter in registry.adapters:
                if not getattr(adapter, "implemented", True):
                    continue
                if adapter.id in adapter_dirs:
                    project_entries.append(
                        self._adapter_probe_entry(registry, adapter, adapter_dirs[adapter.id])
                    )
                elif not selected_projects and adapter.detect(root, root):
                    project_entries.append(self._adapter_probe_entry(registry, adapter, root))
        else:
            rel = self.ws.relative(project_dir)
            selected_projects = [info for info in detected if info.path == rel]
            adapters: list[Any] = []
            for adapter in registry.adapters:
                if not getattr(adapter, "implemented", True):
                    continue
                try:
                    if adapter.detect(root, project_dir):
                        adapters.append(adapter)
                except Exception:  # noqa: BLE001
                    continue
            for adapter in adapters:
                project_entries.append(self._adapter_probe_entry(registry, adapter, project_dir))

        unique_toolchains: dict[str, dict[str, Any]] = {}
        for entry in project_entries:
            for item in entry.get("toolchains", []):
                name = str(item.get("name") or "")
                if not name:
                    continue
                if name in unique_toolchains:
                    existing = unique_toolchains[name]
                    existing["required"] = bool(existing.get("required")) or bool(item.get("required"))
                    existing["adapters"] = sorted(
                        set(existing.get("adapters", [])) | {entry["id"]}
                    )
                    if item.get("installed") and not existing.get("installed"):
                        existing.update(item)
                else:
                    unique_toolchains[name] = {
                        **item,
                        "name": name,
                        "adapters": [entry["id"]],
                    }
        toolchains = sorted(unique_toolchains.values(), key=lambda item: item["name"])
        missing_requirements: list[dict[str, Any]] = []
        for entry in project_entries:
            for item in entry.get("toolchains", []):
                if not item.get("installed") and item.get("required"):
                    missing_requirements.append(
                        {
                            "name": item.get("name"),
                            "adapter": entry["id"],
                            "detail": item.get("detail"),
                            "required": True,
                        }
                    )
        missing_names: dict[str, bool] = {}
        for item in toolchains:
            if not item.get("installed"):
                missing_names[str(item["name"])] = bool(item.get("required"))
        for item in missing_requirements:
            missing_names.setdefault(str(item["name"]), True)
        installation_plans = [
            self._installation_plan(name, required)
            for name, required in sorted(missing_names.items())
        ]
        categories: dict[str, list[str]] = {
            "compilers_and_interpreters": [],
            "build_tools_and_package_managers": [],
            "libraries_and_services": [],
        }
        for item in toolchains:
            name = str(item["name"]).lower()
            if name in _COMPILER_NAMES:
                categories["compilers_and_interpreters"].append(str(item["name"]))
            elif name in _TOOL_NAMES:
                categories["build_tools_and_package_managers"].append(str(item["name"]))
            else:
                categories["libraries_and_services"].append(str(item["name"]))
        verification_summary: dict[str, list[str]] = {
            "verified": [],
            "implemented_unverified": [],
            "missing_toolchain": [],
            "not_implemented": [],
        }
        for entry in project_entries:
            status = str(entry.get("status") or "")
            if status in verification_summary:
                verification_summary[status].append(str(entry["id"]))
        available_managers = [
            name for name in ("apt-get", "dnf", "pacman", "brew", "uv", "pipx")
            if shutil.which(name)
        ]
        report = {
            "workspace_root": str(root),
            "project": self.ws.relative(project_dir),
            "observed_at": utc_now(),
            "toolchains": toolchains,
            "categories": categories,
            "project_requirements": project_entries,
            "projects": [info.to_dict() for info in selected_projects],
            "missing_requirements": missing_requirements,
            "missing_toolchains": [
                item["name"] for item in toolchains if not item.get("installed")
            ],
            "verification": verification_summary,
            "adapters": [
                {
                    "id": entry["id"],
                    "status": entry["status"],
                    "verification": entry["verification"],
                    "project": entry["project"],
                }
                for entry in project_entries
            ],
            "available_package_managers": available_managers,
            "installation_plans": installation_plans,
            "installation_note": "Installation plans are proposals only; nothing was installed.",
            "verified_operations": [
                {"adapter": entry["id"], "status": entry["status"]}
                for entry in project_entries
                if entry["status"] == "verified"
            ],
            "unverified_operations": [
                {"adapter": entry["id"], "status": entry["status"]}
                for entry in project_entries
                if entry["status"] in {"implemented_unverified", "missing_toolchain", "not_implemented"}
            ],
        }
        self._audit(
            "ide_toolchains",
            "ALLOW",
            {
                "project": report["project"],
                "toolchains": len(toolchains),
                "missing": len(report["missing_toolchains"]),
            },
        )
        return report

    # -- scaffolds -----------------------------------------------------------
    def list_scaffolds(self) -> dict[str, Any]:
        self.ws._require_live("ide_scaffold_plan", write=False)
        entries: list[dict[str, Any]] = []
        for kind in SCAFFOLD_KINDS:
            required = list(_SCAFFOLD_TOOLCHAINS.get(kind, ()))
            missing = [name for name in required if shutil.which(name) is None]
            if missing:
                status = "missing_toolchain"
            elif kind in _SCAFFOLD_VERIFIED:
                status = "verified"
            else:
                status = "implemented_unverified"
            entries.append(
                {
                    "kind": kind,
                    "required_toolchains": required,
                    "missing_toolchains": missing,
                    "verification": status,
                }
            )
        return {
            "kinds": entries,
            "supported": list(SCAFFOLD_KINDS),
            "observed_at": utc_now(),
        }

    def _resolve_scaffold_destination(self, destination: str) -> Path:
        if not isinstance(destination, str) or not destination.strip():
            raise BridgeError("destination must be a non-empty path", "INVALID_ARGUMENT")
        target = self.ws.resolve(destination)
        if target == self.ws.root:
            raise BridgeError("refusing to scaffold into the workspace root", "PATH_DENIED")
        if not target.is_relative_to(self.ws.root):
            raise BridgeError("destination escapes the workspace root", "PATH_DENIED")
        if target.exists() and not target.is_dir():
            raise BridgeError(f"destination is not a directory: {destination}", "NOT_A_DIRECTORY")
        return target

    def scaffold_plan(
        self,
        kind: str,
        destination: str,
        project_name: str | None = None,
        approve: bool = False,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_scaffold_plan", write=False)
        normalized = str(kind or "").strip().lower()
        if normalized not in SCAFFOLD_KINDS:
            self._audit("ide_scaffold_plan", "DENY", {"code": "UNSUPPORTED_SCAFFOLD", "kind": kind})
            raise BridgeError(
                f"unsupported scaffold kind {kind!r}; supported: " + ", ".join(SCAFFOLD_KINDS),
                "UNSUPPORTED_SCAFFOLD",
            )
        target = self._resolve_scaffold_destination(destination)
        if target.exists():
            try:
                existing = list(target.iterdir())
            except OSError as exc:
                raise BridgeError(f"cannot inspect destination: {type(exc).__name__}", "PATH_DENIED") from exc
            if existing:
                self._audit("ide_scaffold_plan", "DENY", {"code": "PATH_EXISTS", "destination": destination})
                raise BridgeError(
                    f"destination is not empty: {self.ws.relative(target)}; choose a new directory",
                    "PATH_EXISTS",
                )
        display, ident = _safe_name(project_name, target.name)
        files = _scaffold_files(normalized, project_name, target.name)
        if len(files) > MAX_PLAN_FILES:
            raise BridgeError("scaffold plan has too many files", "TOO_LARGE")
        expected: list[dict[str, Any]] = []
        file_payloads: list[dict[str, Any]] = []
        for rel_path, content in sorted(files.items()):
            rel = Path(rel_path)
            if rel.is_absolute() or ".." in rel.parts:
                raise BridgeError("scaffold template produced an unsafe path", "PATH_DENIED")
            raw = content.encode("utf-8")
            expected.append(
                {
                    "path": rel.as_posix(),
                    "bytes": len(raw),
                    "sha256": _sha256_bytes(raw),
                }
            )
            file_payloads.append(
                {
                    "path": rel.as_posix(),
                    "sha256": _sha256_bytes(raw),
                    "bytes": len(raw),
                    "content": content,
                }
            )
        required_tools = list(_SCAFFOLD_TOOLCHAINS.get(normalized, ()))
        missing = [name for name in required_tools if shutil.which(name) is None]
        if missing:
            verification = {
                "status": "missing_toolchain",
                "required_toolchains": required_tools,
                "missing_toolchains": missing,
                "note": "Files can be generated, but building/running requires the missing toolchain.",
            }
        elif normalized in _SCAFFOLD_VERIFIED:
            verification = {
                "status": "verified",
                "required_toolchains": required_tools,
                "missing_toolchains": [],
                "note": "Deterministic scaffold source; toolchain is installed.",
            }
        else:
            verification = {
                "status": "implemented_unverified",
                "required_toolchains": required_tools,
                "missing_toolchains": [],
                "note": "Template is implemented; full end-to-end verification was not observed on this machine.",
            }
        plan_id = f"scaffold-{int(time.time())}-{os.urandom(4).hex()}"
        plan = {
            "plan_id": plan_id,
            "kind": normalized,
            "project_name": display,
            "identifier": ident,
            "destination": self.ws.relative(target),
            "absolute_destination": str(target),
            "expected_files": expected,
            "verification": verification,
            "approval_required": True,
            "write_scope_ok": bool(
                not self.ws.read_only
                and (
                    not self.ws.write_allow
                    or target.relative_to(self.ws.root).parts[0] in self.ws.write_allow
                )
            ),
            "policy": self.ws.policy(),
            "status": "planned",
            "created_at": utc_now(),
            "files": file_payloads,
        }
        _write_private_json(
            _record_path(self._scaffold_dir, plan_id, r"scaffold-[A-Za-z0-9-]+"),
            plan,
        )
        self._audit(
            "ide_scaffold_plan",
            "ALLOW",
            {"plan_id": plan_id, "kind": normalized, "destination": plan["destination"], "files": len(expected)},
        )
        public_plan = {key: value for key, value in plan.items() if key != "files"}
        return public_plan

    def scaffold_apply(self, plan_id: str, approve: bool = False) -> dict[str, Any]:
        self.ws._require_live("ide_scaffold_apply", write=True)
        path = _record_path(self._scaffold_dir, plan_id, r"scaffold-[A-Za-z0-9-]+")
        if not path.is_file():
            raise BridgeError(f"unknown scaffold plan: {plan_id}", "PLAN_NOT_FOUND")
        plan = _read_json(path)
        if plan.get("status") == "applied":
            raise BridgeError(f"scaffold plan was already applied: {plan_id}", "PLAN_ALREADY_USED")
        destination = str(plan.get("destination") or "")
        target = self._resolve_scaffold_destination(destination)
        if self.ws.relative(target) != destination:
            raise BridgeError("scaffold destination changed unexpectedly", "PLAN_CHANGED")
        # Approval is tied to the exact destination and write scope.
        self.ws._require_write_scope("ide_scaffold_apply", target, approve)
        if target.exists():
            try:
                if any(target.iterdir()):
                    self._audit(
                        "ide_scaffold_apply",
                        "DENY",
                        {"code": "PATH_EXISTS", "plan_id": plan_id, "destination": destination},
                    )
                    raise BridgeError(
                        f"destination is no longer empty: {destination}",
                        "PATH_EXISTS",
                    )
            except OSError as exc:
                raise BridgeError(f"cannot inspect destination: {type(exc).__name__}", "PATH_DENIED") from exc
        files = plan.get("files")
        if not isinstance(files, list) or not files:
            raise BridgeError("scaffold plan has no files", "PLAN_NOT_FOUND")
        # Collision check across every file before creating anything.
        for item in files:
            rel = str(item.get("path") or "")
            if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
                raise BridgeError("scaffold plan contains an unsafe path", "PATH_DENIED")
            candidate = (target / rel).resolve()
            if not candidate.is_relative_to(target):
                raise BridgeError("scaffold file escapes destination", "PATH_DENIED")
            if candidate.exists() or candidate.is_symlink():
                self._audit(
                    "ide_scaffold_apply",
                    "DENY",
                    {"code": "PATH_EXISTS", "plan_id": plan_id, "path": rel},
                )
                raise BridgeError(
                    f"refusing to overwrite existing path: {destination}/{rel}",
                    "PATH_EXISTS",
                )
        created: list[Path] = []
        created_dirs: list[Path] = []
        results: list[dict[str, Any]] = []
        try:
            if not target.exists():
                target.mkdir(parents=True, exist_ok=False)
                created_dirs.append(target)
            for item in files:
                rel = str(item["path"])
                content = str(item.get("content", ""))
                raw = content.encode("utf-8")
                if _sha256_bytes(raw) != item.get("sha256"):
                    raise BridgeError(
                        f"scaffold plan content hash mismatch for {rel}",
                        "PLAN_CHANGED",
                    )
                destination_file = target / rel
                parent = destination_file.parent
                missing_parents: list[Path] = []
                cursor = parent
                while cursor != target and not cursor.exists():
                    missing_parents.append(cursor)
                    cursor = cursor.parent
                for directory in reversed(missing_parents):
                    directory.mkdir(mode=0o755)
                    created_dirs.append(directory)
                _atomic_write(destination_file, raw, 0o644)
                created.append(destination_file)
                results.append(
                    {
                        "path": f"{destination}/{rel}",
                        "bytes": len(raw),
                        "sha256": _sha256_bytes(raw),
                        "created": True,
                    }
                )
        except Exception as exc:
            for file in reversed(created):
                try:
                    file.unlink()
                except OSError:
                    pass
            for directory in reversed(created_dirs):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            if isinstance(exc, BridgeError):
                self._audit(
                    "ide_scaffold_apply",
                    "DENY",
                    {"code": exc.code, "plan_id": plan_id},
                )
                raise
            raise BridgeError(
                f"scaffold apply failed and was rolled back: {type(exc).__name__}: {str(exc)[:200]}",
                "SCAFFOLD_FAILED",
            ) from exc
        plan["status"] = "applied"
        plan["applied_at"] = utc_now()
        plan["created_files"] = [item["path"] for item in results]
        _write_private_json(path, plan)
        self._audit(
            "ide_scaffold_apply",
            "ALLOW",
            {"plan_id": plan_id, "destination": destination, "files": len(results)},
        )
        return {
            "plan_id": plan_id,
            "status": "applied",
            "kind": plan.get("kind"),
            "destination": destination,
            "files": results,
            "created_count": len(results),
            "verification": plan.get("verification"),
            "applied_at": plan["applied_at"],
        }

    # -- dependency plans ----------------------------------------------------
    def _detect_ecosystem(self, project_dir: Path, explicit: str | None) -> str:
        if explicit:
            raw = str(explicit).strip().lower()
            aliases = {
                "python": "python",
                "pip": "python",
                "venv": "python",
                "node": "node",
                "npm": "node",
                "pnpm": "node",
                "yarn": "node",
                "bun": "node",
                "javascript": "node",
                "typescript": "node",
                "cargo": "cargo",
                "rust": "cargo",
                "go": "go",
                "gradle": "gradle",
                "maven": "maven",
                "mvn": "maven",
                "dotnet": "dotnet",
                "nuget": "dotnet",
                "flutter": "flutter",
                "dart": "flutter",
                "pub": "flutter",
            }
            if raw not in aliases:
                raise BridgeError(
                    f"unknown ecosystem {explicit!r}; expected one of: "
                    + ", ".join(sorted(set(aliases.values()))),
                    "INVALID_ARGUMENT",
                )
            return aliases[raw]
        checks = (
            ("python", ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")),
            ("node", ("package.json",)),
            ("cargo", ("Cargo.toml",)),
            ("go", ("go.mod",)),
            ("gradle", ("build.gradle", "build.gradle.kts", "settings.gradle")),
            ("maven", ("pom.xml",)),
            ("dotnet", ()),
            ("flutter", ("pubspec.yaml",)),
        )
        for ecosystem, markers in checks:
            if markers and any((project_dir / marker).is_file() for marker in markers):
                return ecosystem
        if list(project_dir.glob("*.csproj")) or list(project_dir.glob("*.fsproj")) or list(project_dir.glob("*.sln")):
            return "dotnet"
        raise BridgeError(
            "could not detect a dependency ecosystem for this project; pass ecosystem explicitly",
            "ECOSYSTEM_NOT_FOUND",
        )

    def _cache_env(self, ecosystem: str) -> dict[str, str]:
        cache_root = Path(self.ws.data) / "dependency_caches" / ecosystem
        if ecosystem == "python":
            return {"PIP_CACHE_DIR": str(cache_root / "pip")}
        if ecosystem == "node":
            return {
                "npm_config_cache": str(cache_root / "npm"),
                "YARN_CACHE_FOLDER": str(cache_root / "yarn"),
                "PNPM_HOME": str(cache_root / "pnpm"),
            }
        if ecosystem == "go":
            return {
                "GOCACHE": str(cache_root / "go-build"),
                "GOMODCACHE": str(cache_root / "go-mod"),
                "GOPATH": str(cache_root / "gopath"),
            }
        if ecosystem == "gradle":
            return {"GRADLE_USER_HOME": str(cache_root / "gradle")}
        if ecosystem == "dotnet":
            return {
                "NUGET_PACKAGES": str(cache_root / "nuget"),
                "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                "DOTNET_NOLOGO": "1",
            }
        if ecosystem == "flutter":
            return {"PUB_CACHE": str(cache_root / "pub")}
        if ecosystem == "cargo":
            # Do not override CARGO_HOME: rustup proxies depend on the installed
            # toolchain there. Offline steps rely on the existing cargo cache.
            return {}
        return {}

    def _lockfiles(self, project_dir: Path, ecosystem: str) -> list[str]:
        names = {
            "python": ("requirements.txt", "poetry.lock", "uv.lock", "pdm.lock", "Pipfile.lock"),
            "node": ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb"),
            "cargo": ("Cargo.lock",),
            "go": ("go.sum",),
            "gradle": ("gradle.lockfile",),
            "maven": (".mvn/maven.config",),
            "dotnet": ("packages.lock.json",),
            "flutter": ("pubspec.lock",),
        }.get(ecosystem, ())
        result: list[str] = []
        for name in names:
            candidate = project_dir / name
            if candidate.is_file():
                result.append(name)
        return result

    def dependency_plan(
        self,
        project: str | None = None,
        ecosystem: str | None = None,
        allow_network: bool = False,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_dependency_plan", write=False)
        project_dir = self.ws.resolve(project) if project else self.ws.root
        if not project_dir.is_dir():
            raise BridgeError(
                f"not a directory: {self.ws.relative(project_dir)}",
                "NOT_A_DIRECTORY",
            )
        eco = self._detect_ecosystem(project_dir, ecosystem)
        cache_env = self._cache_env(eco)
        cache_dir = Path(self.ws.data) / "dependency_caches" / eco
        if eco == "python":
            venv_python = project_dir / ".venv" / "bin" / "python"
            base_python = str(venv_python) if venv_python.is_file() else (shutil.which("python3") or "python3")
            requirements = project_dir / "requirements.txt"
            pyproject = project_dir / "pyproject.toml"
            steps: list[dict[str, Any]] = []
            if not venv_python.is_file():
                steps.append(
                    {
                        "id": "python-venv",
                        "argv": [base_python, "-m", "venv", ".venv"],
                        "cwd": self.ws.relative(project_dir),
                        "uses_network": False,
                        "offline": True,
                        "description": "Create a project-local Python virtual environment.",
                    }
                )
                python_exec = str(project_dir / ".venv" / "bin" / "python")
                python_display = ".venv/bin/python"
            else:
                python_exec = str(venv_python)
                python_display = ".venv/bin/python"
            has_requirements = False
            if requirements.is_file():
                raw_req = requirements.read_text(encoding="utf-8", errors="replace")
                has_requirements = any(
                    line.strip() and not line.strip().startswith("#")
                    for line in raw_req.splitlines()
                )
                if has_requirements:
                    steps.append(
                        {
                            "id": "python-requirements",
                            "argv": [python_exec, "-m", "pip", "install", "-r", "requirements.txt"],
                            "cwd": self.ws.relative(project_dir),
                            "uses_network": True,
                            "offline": False,
                            "description": "Install pinned Python requirements from requirements.txt.",
                        }
                    )
                else:
                    steps.append(
                        {
                            "id": "python-requirements",
                            "argv": [
                                python_exec,
                                "-m",
                                "pip",
                                "install",
                                "--no-index",
                                "--disable-pip-version-check",
                                "-r",
                                "requirements.txt",
                            ],
                            "cwd": self.ws.relative(project_dir),
                            "uses_network": False,
                            "offline": True,
                            "description": "Empty requirements file: offline no-op check.",
                        }
                    )
            if pyproject.is_file():
                steps.append(
                    {
                        "id": "python-project",
                        "argv": [python_exec, "-m", "pip", "install", "--no-build-isolation", "-e", "."],
                        "cwd": self.ws.relative(project_dir),
                        "uses_network": True,
                        "offline": False,
                        "description": "Install the local project in editable mode (may fetch build dependencies).",
                    }
                )
            if not steps:
                steps.append(
                    {
                        "id": "python-check",
                        "argv": [base_python, "-m", "pip", "check"],
                        "cwd": self.ws.relative(project_dir),
                        "uses_network": False,
                        "offline": True,
                        "description": "No dependency manifests were found; verify the environment.",
                    }
                )
            offline_steps = [
                {
                    "id": "python-offline-requirements",
                    "argv": [
                        python_exec,
                        "-m",
                        "pip",
                        "install",
                        "--no-index",
                        "--disable-pip-version-check",
                        "-r",
                        "requirements.txt",
                    ],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Install from an offline wheelhouse/cache only (does not download).",
                    "precondition": "requirements.txt exists and wheels are available in PIP_CACHE_DIR or a wheelhouse.",
                }
            ]
            preserve_locks = ["requirements.txt"] if requirements.is_file() else []
            preserve_locks.extend(
                name
                for name in ("poetry.lock", "uv.lock", "pdm.lock", "Pipfile.lock")
                if (project_dir / name).is_file()
            )
        elif eco == "node":
            manager = "npm"
            if (project_dir / "pnpm-lock.yaml").is_file() or (project_dir / "pnpm-workspace.yaml").is_file():
                manager = "pnpm"
            elif (project_dir / "yarn.lock").is_file():
                manager = "yarn"
            elif (project_dir / "bun.lockb").is_file():
                manager = "bun"
            has_lock = any(
                (project_dir / name).is_file()
                for name in ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb")
            )
            has_dependencies = True
            try:
                manifest = json.loads((project_dir / "package.json").read_text(encoding="utf-8"))
                if isinstance(manifest, dict):
                    dependency_keys = (
                        "dependencies",
                        "devDependencies",
                        "optionalDependencies",
                        "peerDependencies",
                    )
                    has_dependencies = any(
                        isinstance(manifest.get(key), dict) and bool(manifest.get(key))
                        for key in dependency_keys
                    )
            except (OSError, ValueError):
                has_dependencies = True
            if manager == "pnpm":
                primary = ["pnpm", "install", "--frozen-lockfile"] if has_lock else ["pnpm", "install"]
                offline = ["pnpm", "install", "--offline", "--frozen-lockfile"] if has_lock else ["pnpm", "install", "--offline"]
            elif manager == "yarn":
                primary = ["yarn", "install", "--immutable"] if has_lock else ["yarn", "install"]
                offline = ["yarn", "install", "--offline", "--immutable"] if has_lock else ["yarn", "install", "--offline"]
            elif manager == "bun":
                primary = ["bun", "install", "--frozen-lockfile"] if has_lock else ["bun", "install"]
                offline = ["bun", "install", "--offline"]
            else:
                primary = ["npm", "ci", "--ignore-scripts=false"] if has_lock else ["npm", "install"]
                offline = ["npm", "ci", "--offline", "--ignore-scripts"] if has_lock else ["npm", "install", "--offline"]
            if not has_dependencies:
                primary = list(offline)
            steps = [
                {
                    "id": "node-install",
                    "argv": primary,
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": bool(has_dependencies),
                    "offline": not has_dependencies,
                    "description": (
                        f"Install Node dependencies with {manager}; preserves the lockfile."
                        if has_dependencies
                        else f"No external Node dependencies declared; offline {manager} check preserving the lockfile."
                    ),
                }
            ]
            offline_steps = [
                {
                    "id": "node-offline",
                    "argv": offline,
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": f"Install Node dependencies from the local {manager} cache only.",
                    "precondition": "Dependencies are already present in the isolated cache.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        elif eco == "cargo":
            locked = (project_dir / "Cargo.lock").is_file()
            fetch_argv = ["cargo", "fetch", "--locked"] if locked else ["cargo", "fetch"]
            steps = [
                {
                    "id": "cargo-fetch",
                    "argv": fetch_argv,
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Fetch Cargo crates declared in Cargo.toml/Cargo.lock.",
                }
            ]
            offline_steps = [
                {
                    "id": "cargo-offline",
                    "argv": ["cargo", "fetch", "--offline", "--locked"] if locked else ["cargo", "fetch", "--offline"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Resolve crates from the existing local Cargo cache only.",
                    "precondition": "All crates are already cached; Cargo.lock is preserved.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        elif eco == "go":
            steps = [
                {
                    "id": "go-mod-download",
                    "argv": ["go", "mod", "download"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Download Go module dependencies into the isolated module cache.",
                }
            ]
            offline_steps = [
                {
                    "id": "go-mod-offline",
                    "argv": ["go", "mod", "verify"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Verify modules already present in the isolated cache without network access.",
                    "precondition": "Modules are already in GOMODCACHE; go.sum is preserved.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        elif eco == "gradle":
            wrapper = project_dir / "gradlew"
            runner = [str(wrapper)] if wrapper.is_file() and os.access(wrapper, os.X_OK) else ["gradle"]
            steps = [
                {
                    "id": "gradle-dependencies",
                    "argv": [*runner, "dependencies"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Resolve Gradle dependencies into the isolated Gradle user home.",
                }
            ]
            offline_steps = [
                {
                    "id": "gradle-offline",
                    "argv": [*runner, "dependencies", "--offline"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Resolve Gradle dependencies from the isolated cache only.",
                    "precondition": "Dependencies are already cached in GRADLE_USER_HOME.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        elif eco == "maven":
            local_repo = str(cache_dir / "m2")
            steps = [
                {
                    "id": "maven-go-offline",
                    "argv": ["mvn", "-B", f"-Dmaven.repo.local={local_repo}", "dependency:go-offline"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Download Maven dependencies into the isolated local repository.",
                }
            ]
            offline_steps = [
                {
                    "id": "maven-offline",
                    "argv": ["mvn", "-B", "-o", f"-Dmaven.repo.local={local_repo}", "dependency:resolve"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Resolve Maven dependencies offline from the isolated local repository.",
                    "precondition": "Dependencies are already present in the isolated local repository.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        elif eco == "dotnet":
            steps = [
                {
                    "id": "dotnet-restore",
                    "argv": ["dotnet", "restore", "--locked-mode"]
                    if (project_dir / "packages.lock.json").is_file()
                    else ["dotnet", "restore"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Restore NuGet packages into the isolated NuGet cache.",
                }
            ]
            offline_steps = [
                {
                    "id": "dotnet-offline",
                    "argv": ["dotnet", "restore", "--no-http-cache", "--ignore-failed-sources"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Restore from local NuGet cache only when network is disabled.",
                    "precondition": "Packages are already present in NUGET_PACKAGES.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        else:  # flutter / dart
            steps = [
                {
                    "id": "pub-get",
                    "argv": ["flutter", "pub", "get"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": True,
                    "offline": False,
                    "description": "Download Flutter/Dart packages into the isolated PUB_CACHE.",
                }
            ]
            offline_steps = [
                {
                    "id": "pub-get-offline",
                    "argv": ["flutter", "pub", "get", "--offline"],
                    "cwd": self.ws.relative(project_dir),
                    "uses_network": False,
                    "offline": True,
                    "description": "Resolve Flutter/Dart packages from the isolated cache only.",
                    "precondition": "Packages are already cached in PUB_CACHE; pubspec.lock is preserved.",
                }
            ]
            preserve_locks = self._lockfiles(project_dir, eco)
        lockfiles = []
        for name in preserve_locks:
            candidate = project_dir / name
            if candidate.is_file():
                lockfiles.append(
                    {
                        "path": self.ws.relative(candidate),
                        "sha256": _sha256_file(candidate),
                        "preserve": True,
                    }
                )
        requires_network = any(step["uses_network"] for step in steps)
        plan_id = f"dep-{int(time.time())}-{os.urandom(4).hex()}"
        plan = {
            "plan_id": plan_id,
            "project": self.ws.relative(project_dir),
            "ecosystem": eco,
            "steps": steps,
            "offline_steps": offline_steps,
            "download_steps": [step for step in steps if step["uses_network"]],
            "requires_network": requires_network,
            "network_authorized": bool(allow_network and requires_network),
            "cache_dir": str(cache_dir),
            "cache_env": cache_env,
            "lockfiles": lockfiles,
            "approval_required": True,
            "network_authorization_required": requires_network,
            "policy": self.ws.policy(),
            "sandbox": sandbox_status(),
            "status": "planned",
            "created_at": utc_now(),
        }
        _write_private_json(
            _record_path(self._dependency_dir, plan_id, r"dep-[A-Za-z0-9-]+"),
            plan,
        )
        self._audit(
            "ide_dependency_plan",
            "ALLOW",
            {
                "plan_id": plan_id,
                "project": plan["project"],
                "ecosystem": eco,
                "requires_network": requires_network,
                "allow_network": bool(allow_network),
            },
        )
        return {key: value for key, value in plan.items() if key != "cache_env"}

    def _filtered_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        base_keys = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
        env = {key: os.environ[key] for key in base_keys if key in os.environ}
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        for key, value in (extra or {}).items():
            text_key = str(key)
            if is_secret_env_key(text_key) or text_key.startswith("BRIDGE_"):
                continue
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text_key):
                continue
            env[text_key] = str(value)
        return env

    def _run_step(
        self,
        step: Mapping[str, Any],
        project_dir: Path,
        *,
        authorize_network: bool,
        cache_env: Mapping[str, str],
        timeout_seconds: int,
    ) -> dict[str, Any]:
        argv = [str(item) for item in step.get("argv", [])]
        if not argv:
            raise BridgeError(f"dependency step {step.get('id')!r} has no command", "INVALID_ARGUMENT")
        uses_network = bool(step.get("uses_network"))
        if uses_network and not authorize_network:
            self._audit(
                "ide_prepare_dependencies",
                "DENY",
                {"code": "NETWORK_NOT_AUTHORIZED", "step": step.get("id")},
            )
            raise BridgeError(
                f"dependency step {step.get('id')!r} needs explicit network authorization",
                "NETWORK_NOT_AUTHORIZED",
            )
        started = time.perf_counter()
        status = sandbox_status()
        will_isolate = bool(status.get("available") and status.get("backend") == "bwrap")
        cache_keys = list(cache_env.keys())
        effective_cache: dict[str, str] = {}
        for key in cache_keys:
            if key == "DOTNET_CLI_TELEMETRY_OPTOUT":
                effective_cache[key] = "1"
            elif will_isolate:
                leaf = re.sub(r"[^A-Za-z0-9_.-]+", "-", key)
                effective_cache[key] = f"/bridge-scratch/tmp/bridge-cache/{leaf}"
            else:
                effective_cache[key] = str(cache_env[key])
        env = self._filtered_env({**effective_cache, **dict(step.get("env") or {})})
        command = None
        try:
            command = prepare_command(
                argv,
                workspace_root=self.ws.root,
                cwd=project_dir,
                write_paths=(project_dir,),
                env=env,
                allow_unisolated=True,
                allow_network=bool(uses_network and authorize_network),
            )
            # Inside an isolated sandbox the host data cache is not mounted.
            # Create matching directories in the command's private scratch
            # tree; for unisolated runs use the isolated data cache directory.
            if cache_keys:
                if command.isolated and command.scratch_dir is not None:
                    scratch_cache = command.scratch_dir / "tmp" / "bridge-cache"
                    scratch_cache.mkdir(parents=True, exist_ok=True)
                    for key in cache_keys:
                        if key == "DOTNET_CLI_TELEMETRY_OPTOUT":
                            continue
                        leaf = re.sub(r"[^A-Za-z0-9_.-]+", "-", key)
                        (scratch_cache / leaf).mkdir(parents=True, exist_ok=True)
                else:
                    for key in cache_keys:
                        if key == "DOTNET_CLI_TELEMETRY_OPTOUT":
                            continue
                        Path(cache_env[key]).mkdir(parents=True, exist_ok=True)
            exec_env = dict(command.env)
            started_proc: subprocess.Popen[str] | None = None
            try:
                started_proc = subprocess.Popen(  # noqa: S603 - planned argv, no shell
                    command.argv,
                    cwd=str(project_dir),
                    env=exec_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                try:
                    stdout, stderr = started_proc.communicate(timeout=timeout_seconds)
                    exit_code: int | None = started_proc.returncode
                    timed_out = False
                except subprocess.TimeoutExpired:
                    timed_out = True
                    exit_code = None
                    try:
                        os.killpg(os.getpgid(started_proc.pid), signal.SIGTERM)
                    except (OSError, ProcessLookupError):
                        try:
                            started_proc.terminate()
                        except OSError:
                            pass
                    try:
                        stdout, stderr = started_proc.communicate(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(os.getpgid(started_proc.pid), signal.SIGKILL)
                        except (OSError, ProcessLookupError):
                            try:
                                started_proc.kill()
                            except OSError:
                                pass
                        stdout, stderr = started_proc.communicate(timeout=1.0)
                stdout = stdout or ""
                stderr = stderr or ""
            except OSError as exc:
                exit_code = None
                stdout = ""
                stderr = f"{type(exc).__name__}: {str(exc)[:300]}"
                timed_out = False
            duration_ms = round((time.perf_counter() - started) * 1000, 1)
            outcome = (
                "timed_out"
                if timed_out
                else "ok"
                if exit_code == 0
                else "nonzero_exit"
            )
            return {
                "id": step.get("id"),
                "argv": argv,
                "cwd": self.ws.relative(project_dir),
                "uses_network": uses_network,
                "network_enabled": bool(uses_network and authorize_network),
                "exit_code": exit_code,
                "outcome": outcome,
                "ok": bool(outcome == "ok"),
                "timed_out": timed_out,
                "duration_ms": duration_ms,
                "stdout": stdout[-MAX_OUTPUT_CHARS:],
                "stderr": stderr[-MAX_OUTPUT_CHARS:],
                "stdout_truncated": len(stdout) > MAX_OUTPUT_CHARS,
                "stderr_truncated": len(stderr) > MAX_OUTPUT_CHARS,
                "sandbox": {
                    "backend": command.backend,
                    "isolated": command.isolated,
                    "network": command.network,
                },
            }
        except SandboxError as exc:
            raise BridgeError(exc.message, exc.code) from exc
        finally:
            if command is not None:
                cleanup = getattr(command, "cleanup", None)
                if callable(cleanup):
                    try:
                        cleanup()
                    except Exception:
                        pass

    def prepare_dependencies(
        self,
        plan_id: str,
        approve: bool = False,
        authorize_network: bool = False,
    ) -> dict[str, Any]:
        self.ws._require_live("ide_prepare_dependencies", write=True)
        path = _record_path(self._dependency_dir, plan_id, r"dep-[A-Za-z0-9-]+")
        if not path.is_file():
            raise BridgeError(f"unknown dependency plan: {plan_id}", "PLAN_NOT_FOUND")
        plan = _read_json(path)
        if plan.get("status") in {"executing", "executed", "completed"}:
            raise BridgeError(
                f"dependency plan was already executed: {plan_id}",
                "PLAN_ALREADY_USED",
            )
        project_rel = str(plan.get("project") or ".")
        project_dir = self.ws.resolve(project_rel)
        if not project_dir.is_dir():
            raise BridgeError(f"project directory is missing: {project_rel}", "NOT_A_DIRECTORY")
        self.ws._require_write_scope("ide_prepare_dependencies", project_dir, approve)
        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            raise BridgeError("dependency plan has no steps", "PLAN_NOT_FOUND")
        requires_network = bool(plan.get("requires_network"))
        if requires_network and not authorize_network:
            self._audit(
                "ide_prepare_dependencies",
                "DENY",
                {"code": "NETWORK_NOT_AUTHORIZED", "plan_id": plan_id},
            )
            raise BridgeError(
                "this dependency plan needs network access; repeat with authorize_network=true "
                "after reviewing the exact download commands",
                "NETWORK_NOT_AUTHORIZED",
            )
        # Preserve lockfile identities and detect changes made by the tools.
        lockfiles = plan.get("lockfiles") if isinstance(plan.get("lockfiles"), list) else []
        before_locks = {str(item.get("path")): _sha256_file(self.ws.root / str(item.get("path"))) for item in lockfiles}
        plan["status"] = "executing"
        plan["executing_at"] = utc_now()
        _write_private_json(path, plan)
        cache_env = {str(k): str(v) for k, v in (plan.get("cache_env") or {}).items()}
        timeout = int(plan.get("timeout_seconds") or MAX_STEP_SECONDS)
        started = time.perf_counter()
        results: list[dict[str, Any]] = []
        ok = True
        try:
            for step in steps:
                result = self._run_step(
                    step,
                    project_dir,
                    authorize_network=bool(authorize_network),
                    cache_env=cache_env,
                    timeout_seconds=timeout,
                )
                results.append(result)
                if not result.get("ok"):
                    ok = False
                    break
        except BridgeError as exc:
            plan["status"] = "planned" if exc.code == "NETWORK_NOT_AUTHORIZED" else "failed"
            plan["last_error"] = {"code": exc.code, "message": exc.message}
            _write_private_json(path, plan)
            raise
        except Exception as exc:  # noqa: BLE001 - keep the durable record truthful
            plan["status"] = "failed"
            plan["last_error"] = {"code": "UNEXPECTED", "message": f"{type(exc).__name__}: {str(exc)[:200]}"}
            _write_private_json(path, plan)
            raise
        after_locks = {str(item.get("path")): _sha256_file(self.ws.root / str(item.get("path"))) for item in lockfiles}
        lockfile_changes = [
            {
                "path": rel,
                "before_sha256": before_locks.get(rel),
                "after_sha256": after_locks.get(rel),
                "changed": before_locks.get(rel) != after_locks.get(rel),
            }
            for rel in sorted(set(before_locks) | set(after_locks))
        ]
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        status = "completed" if ok else "failed"
        plan["status"] = "executed" if ok else "failed"
        plan["finished_at"] = utc_now()
        plan["outcome"] = status
        _write_private_json(path, plan)
        record = {
            "ok": ok,
            "plan_id": plan_id,
            "project": project_rel,
            "ecosystem": plan.get("ecosystem"),
            "status": status,
            "outcome": status,
            "network_authorized": bool(authorize_network and requires_network),
            "requires_network": requires_network,
            "steps": results,
            "executed_commands": [
                {"argv": item["argv"], "cwd": item["cwd"], "exit_code": item["exit_code"]}
                for item in results
            ],
            "duration_ms": duration_ms,
            "lockfiles": lockfile_changes,
            "cache": {
                "directory": plan.get("cache_dir"),
                "isolated": True,
                "note": "Isolated sandbox steps use the private scratch cache; unisolated steps use the data cache.",
            },
            "sandbox": sandbox_status(),
            "finished_at": plan["finished_at"],
        }
        self.ws._append(
            self.ws.runs_path,
            {
                "run_id": f"deps-{int(time.time())}-{os.urandom(3).hex()}",
                "kind": "dependencies",
                "label": f"{project_rel}:deps:{plan.get('ecosystem')}",
                **record,
            },
        )
        self._audit(
            "ide_prepare_dependencies",
            "ALLOW",
            {
                "plan_id": plan_id,
                "project": project_rel,
                "ok": ok,
                "network": bool(authorize_network and requires_network),
                "steps": len(results),
            },
        )
        return record


__all__ = ["LifecycleService", "SCAFFOLD_KINDS"]
