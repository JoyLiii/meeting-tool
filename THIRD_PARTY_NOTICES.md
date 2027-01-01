# Third-party notices

The source code of this project is released under the MIT License (see LICENSE).
The items below were not written for this project. Each stays under its own licence.

## 1. Included in this repository

### Silero VAD model

File: `meeting_tool/desk/assets/silero_vad_v6.onnx`
Source: Silero VAD, https://github.com/snakers4/silero-vad , in the form redistributed
inside the faster-whisper 1.2.1 Python package (`faster_whisper/assets/silero_vad_v6.onnx`).
The file is an unmodified copy (SHA-256
4cbf549b8326f60f80f2536d9eefeb450a9abe83365a098031c89719f1be17d2).

    MIT License

    Copyright (c) 2020-present Silero Team

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.

### faster-whisper (voice-activity-detection wrapper)

`meeting_tool/segmenter.py` (streaming VAD and speech-region logic) and
`meeting_tool/desk/vad.py` (ONNX session set-up) follow the way faster-whisper
(`faster_whisper/vad.py`, https://github.com/SYSTRAN/faster-whisper) drives the Silero model.

    MIT License

    Copyright (c) 2023 SYSTRAN

    (same permission notice and disclaimer as printed above)

### Talk shown in the demo animation

File: `docs/demo-analysis.gif`
Shows a machine transcript, a Chinese translation and hints generated from five minutes of
"Making of GoDoctor: an MCP server for Go development" by Daniela Petruzalek, FOSDEM 2026,
https://archive.fosdem.org/2026/schedule/event/3BD3Z9-making_of_godoctor_an_mcp_server_for_go_development/ .
The recording is licensed under Creative Commons Attribution 2.0 Belgium
(https://creativecommons.org/licenses/by/2.0/be/deed.en). The transcript contains recognition errors
and is not the speaker's own text. The speaker and FOSDEM have not endorsed this project.

## 2. Not included: Python packages you install yourself

Nothing below is distributed with this repository. Installing them means accepting their licences.

| Package | Licence |
|---|---|
| fastapi, pydantic, keyring, ctranslate2, faster-whisper, onnxruntime, pytest (tests only) | MIT |
| uvicorn, starlette, httpx, numpy, websockets | BSD-3-Clause (numpy also bundles code under 0BSD, MIT, Zlib, CC0-1.0) |
| anthropic (Claude API client), pyaudiowpatch, tokenizers, huggingface_hub | Apache-2.0 |
| av (PyAV) | BSD-3-Clause for the bindings; the binary wheel bundles FFmpeg and codec libraries under LGPL/GPL terms |
| nvidia-cublas-cu12, nvidia-cudnn-cu12, nvidia-cuda-nvrtc-cu12 (only for local speech recognition on an NVIDIA GPU) | NVIDIA proprietary licence |

If you redistribute a bundle that contains these packages (for example a copied virtual environment or a frozen executable), you must follow their licences yourself; note in particular the FFmpeg libraries inside the `av` wheel and the NVIDIA libraries.

## 3. Not included: models and services

- **Breeze-ASR-25** by MediaTek Research (https://huggingface.co/MediaTek-Research/Breeze-ASR-25), Apache License 2.0, fine-tuned from OpenAI Whisper large-v2. You download and convert it yourself. Paper: Chou et al., "A Self-Refining Framework for Enhancing ASR Using TTS-Synthesized Data", arXiv:2506.11130 (2025).
- **Whisper** by OpenAI, MIT License (code and model weights).
- **Claude API** by Anthropic: a paid service used with your own API key under Anthropic's terms.
- **Tailscale**, **LiteLLM** and any OpenAI-compatible model gateway are separate products that you install or operate yourself.

## 4. Trademarks

Claude and Anthropic are trademarks of Anthropic, PBC. Tailscale is a trademark of Tailscale Inc. Whisper and OpenAI are trademarks of OpenAI. Windows is a trademark of Microsoft. NVIDIA and CUDA are trademarks of NVIDIA Corporation. Other names belong to their owners. They are used here only to say what this software works with. This project is independent and is not affiliated with, sponsored by, or endorsed by any of these companies.
