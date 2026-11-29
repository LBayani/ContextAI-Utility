# ContextAI Utility

[Русский](README.md)

ContextAI is a local AI assistant for Windows 10 and 11. It is a desktop GUI for Ollama that opens from the Windows Explorer context menu (right-click menu). It answers questions about files and folders, summarizes and annotates files, organizes files into folders, and creates folders and text files. Requests are processed by a local LLM running in Ollama on your computer. The application is written in Rust and uses WebView2 for its window.

**The user interface is in Russian only.** Interface labels below are given in Russian with an English translation. You can write requests in other languages if the selected model supports them. The built-in rules for sorting requests mostly cover Russian; other requests are passed to the model.

## Features

- **AI in the Windows context menu.** A ContextAI submenu for files, folders and the folder background. On Windows 11 it can be added to the main right-click menu, without opening "Show more options".
- **Questions about local files and folders.** The model receives a folder listing and the beginning of each supported file: plain text and source code, Word (`.docx`), Excel (`.xlsx`), PowerPoint (`.pptx`) and OpenDocument.
- **File annotation.** Describes each file in a folder and can save the result as a Markdown file (`Аннотации.md`).
- **File organizer.** Sorts files into folders by type, by file name, or by content, where the folder name matches the text inside the file.
- **File creation and batch editing.** One operation on a list of files needs one confirmation.
- **Images and screenshots** with Ollama vision models.
- **Quick commands** with custom prompts, **skills**, and **MCP (Model Context Protocol) servers**.

## Requirements

- Windows 10 or 11, x64.
- [WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/). It is usually preinstalled on Windows 11.
- [Ollama](https://ollama.com) 0.12.7 or later. If Ollama is missing, the application downloads it on first launch.
- An Ollama model. Working with files requires tool calling support; images require vision support. The default model is `qwen3-vl:2b`, which is downloaded during the initial setup.

`qwen3-vl:2b` may produce reasoning before the answer even when deep thinking is turned off. Another model can be selected in «Настройки» (Settings) → «Модель» (Model).

## Installation

1. Download `ContextAI-v…-win64.zip` from [Releases](../../releases) and extract it to a permanent folder.
2. Run `ContextAI.exe` and wait for the setup to finish. Python and the Visual C++ Runtime are not required.
3. In «Настройки» (Settings) → «Основное» (General), turn on «Подменю «ContextAI» в Проводнике» (ContextAI submenu in Explorer).
4. To let the model change files, open «Настройки» (Settings) → «Доступ» (Access) and turn on «Разрешить инструменты изменения файлов» (Allow file modification tools).

The executable is not code-signed, so Windows SmartScreen may show a warning. If you move the application folder, start the application and turn the submenu on again.

Settings are stored in `%APPDATA%\ContextAI`. If an empty file named `portable.dat` is placed next to `ContextAI.exe`, they are stored in the `data` folder next to the application.

### Windows 11 main context menu

Open «Настройки» (Settings) → «Основное» (General) → «Главное меню Windows 11» (Windows 11 main menu) and click «Установить» (Install).

Windows shows only commands from trusted packages at the first level of the menu. The installer therefore:

- creates a ContextAI certificate and signs the menu package with it;
- deletes the private key immediately after signing;
- requests administrator rights to add the certificate to `LocalMachine\TrustedPeople`.

Installation requires the [Windows SDK](https://developer.microsoft.com/windows/downloads/windows-sdk/) (`makeappx` and `signtool`). Before deleting the application, remove this menu with the «Удалить» (Remove) button. This removes both the package and the certificate.

## Usage

Right-click a file, a folder or an empty area inside a folder and choose a command from the ContextAI submenu. To choose which commands are listed, use the «ПКМ» (right-click menu) checkbox in «Настройки» (Settings) → «Команды» (Commands).

Example requests:

- `What is in this folder?`
- `Put each text file into its own folder named after the file content`
- `Разложи файлы по типам` (sort files by type)
- `Впиши в каждый текстовый файл случайное число от 1 до 2048` (write a random number from 1 to 2048 to each text file)

For simple sorting requests that do not say how to sort, the application asks for the criterion (the question is in Russian).

| Keys | Action |
|---|---|
| Enter / Shift+Enter | Send / new line |
| Esc | Stop the response or hide the window |
| Number keys | Quick commands, when the cursor is not in the input field |
| Ctrl+mouse wheel, Ctrl+=, Ctrl+-, Ctrl+0 | Response text size |
| Ctrl+S | Save annotations |
| Ctrl+Shift+C | Copy the response |
| Ctrl+, | Settings |

## Security and data

- File modification is off by default. An explicit sorting request can be allowed once.
- Every file operation requires confirmation. The «Выполнить все» (Run all) button applies only to creating files and folders within a single request.
- Tools can access the allowed folders (by default Documents, Downloads, Desktop, Pictures and Videos) and the files and folders you select. `C:\Windows` and `Program Files` are blocked.
- Deleted files go to the Recycle Bin. Deletion is available only when the request mentions it.
- When files are replaced in a batch, their previous content is saved in the `backups` folder (the last 30 copies). If a batch write or sorting operation fails, the application tries to undo the changes.
- After changing files, the application checks the result on disk.
- Internet access is needed to download Ollama and models. MCP servers and skills that you add may send data on their own.
- The `rust_startup.log` file contains request text and file paths. Request history is on by default and can be turned off in the settings.

## Limitations

- PDF and legacy Office formats (`.doc`, `.xls`, `.ppt`) are not read.
- Large files and folders are only partly included in the request to the model.
- Model responses can be wrong. Review the list of actions before confirming it.
- Python skills require an installed copy of Python.

## Command line

```bat
ContextAI.exe --doctor
ContextAI.exe --status
ContextAI.exe --hardware
ContextAI.exe --selftest
ContextAI.exe --setup-only
ContextAI.exe --no-ui
```

## Building from source

You need [Rust](https://rustup.rs) (MSVC toolchain) and the Visual Studio C++ build tools.

```bat
build.bat
```

The application is built in `target\release` and copied to `dist\ContextAI`. A separate script, which requires Python, creates the release archive:

```bat
python package_release.py
```

Tests:

```bat
cargo test --release
cargo test --manifest-path shell_ext\Cargo.toml --lib
python tests\scenario_test.py --extra
```

The last test checks file operations with a real model. It requires Ollama to be running and the application to be built.

| Path | Contents |
|---|---|
| `src/` | Rust application |
| `ui/` | User interface (HTML, CSS, JavaScript) |
| `shell_ext/` | Windows 11 context menu DLL (`IExplorerCommand`) |
| `win11_menu/` | Windows 11 menu package and installer |
| `skills/` | Example skill |
| `tests/scenario_test.py` | Test with a real model |

The `*.py` files in the root folder (except `package_release.py`) and the other tests in `tests/` belong to the previous Python version (up to and including 2.1.0).
