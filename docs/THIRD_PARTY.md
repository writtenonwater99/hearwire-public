# Third-party notices

Hearwire itself is licensed under the accompanying [LICENSE](../LICENSE) (FSL-1.1-ALv2); its name, logo and artwork are covered by [TRADEMARKS.md](TRADEMARKS.md). That license does not replace or extend to the upstream components below, which keep their own licenses. The installer provisions Python packages, Kokoro and Pocket playback models, and the four tuned voice states. Model files, virtual environments and exported voice states are excluded from Git. The shipped code is distributed separately from runtime packages downloaded from their upstream registries.

| Component | Findings |
| --- | --- |
| Kyutai Pocket TTS code | MIT. [Upstream license](https://github.com/kyutai-labs/pocket-tts/blob/main/LICENSE) |
| Pocket TTS weights | Both the [non-cloning weights](https://huggingface.co/kyutai/pocket-tts-without-voice-cloning) and cloning model card identify CC BY 4.0. Credit Kyutai, link the license and identify changes when redistributing licensed weights. The card prohibits unauthorized impersonation and cloning without explicit lawful consent. Gated access requires user acceptance. [Model card and prohibited uses](https://huggingface.co/kyutai/pocket-tts) |
| Kokoro code and weights | Apache 2.0 for the reference implementation and model repository. The installer obtains the ONNX conversion and voice bank from the kokoro-onnx release. kokoro-onnx wrapper code is MIT. [Implementation](https://github.com/hexgrad/kokoro) · [Weights](https://huggingface.co/hexgrad/Kokoro-82M) · [ONNX release](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0) |
| Native af_bella | Listed in the upstream voice catalog and distributed in the model repository under its declared Apache 2.0 license. [Catalog](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md) · [Voice asset](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/voices/af_bella.pt) |
| Tuned Bella, Sarah and Heart | Hearwire's tuned Pocket TTS states. Bella, Sarah and Heart are based on Kokoro's Apache-2.0 voice presets `af_bella`, `af_sarah` and `af_heart` by hexgrad. [Source voices](https://huggingface.co/hexgrad/Kokoro-82M/tree/main/voices) |
| Diana | Hearwire voice. Owned by Hearwire, all rights reserved; not covered by the repository's source licence. |
| Optional speaker verification | sherpa-onnx by k2-fsa contributors (Apache-2.0). The WeSpeaker VoxCeleb ResNet34-LM weights are licensed CC BY 4.0 and converted to ONNX by csukuangfj. Hearwire downloads the pinned conversion during enrollment if missing. The conversion repository has no separate license statement. [ONNX source](https://huggingface.co/csukuangfj/speaker-embedding-models) [sherpa-onnx license](https://github.com/k2-fsa/sherpa-onnx/blob/master/LICENSE) · [WeSpeaker model card](https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| Hearwire artwork | Bella's portrait, the tray and app icons and the Hearwire mark are original Hearwire artwork, all rights reserved; not covered by the repository's source licence. See [TRADEMARKS.md](TRADEMARKS.md). |
| Switch cues | Hearwire synthesizes its built-in pitches from code. The optional custom WAV is user-supplied and excluded from Git. [Cue generator](../tools/make_cue.py) |
| sherpa-onnx keyword spotting | Apache-2.0. Uses `sherpa-onnx==1.12.29` and the wheel hashes in `uv.lock`. [Source and license](https://github.com/k2-fsa/sherpa-onnx/tree/v1.12.29) |
| KWS Zipformer GigaSpeech 3.3M, 2024-01-01 | Apache-2.0 per the upstream model documentation. The archive is 17,626,723 bytes with SHA-256 `f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a`. The three int8 components and vocabulary are also verified individually. The model is downloaded on opt-in. [Model documentation](https://k2-fsa.github.io/sherpa/onnx/kws/pretrained_models/index.html) · [Release](https://github.com/k2-fsa/sherpa-onnx/releases/tag/kws-models) |
| Sound mix preview line | `desktop/windows/mix_preview_voice.wav` is a synthetic af_bella line rendered offline with the Apache-2.0 Kokoro weights; the music bed under it is synthesized from code at preview time. [Kokoro weights](https://huggingface.co/hexgrad/Kokoro-82M) |
| Bundled wake smoke WAVs | Synthetic fixtures generated using Apache-2.0 Kokoro weights. `tools/samples/wake-hey-bella.wav` uses af_heart. `tools/samples/wake-near-miss.wav` and `tools/samples/wake-bella-replay.wav` use af_bella. The fixture text and mixes were made for Hearwire. [Kokoro weights](https://huggingface.co/hexgrad/Kokoro-82M) |

## Optional language packs

The explicit `hearwire lang add` command downloads the following unmodified assets. The pack manifest records the upstream release or revision, byte length and SHA-256 for every file.

| Pack | Credits and licensing |
| --- | --- |
| Spanish | Kyutai Pocket TTS Spanish checkpoint and tokenizer, with the upstream Lola state from Common Voice Spanish. CC BY 4.0. [Ungated model card](https://huggingface.co/kyutai/pocket-tts-without-voice-cloning) · [License](https://creativecommons.org/licenses/by/4.0/) |
| Japanese | Hexgrad Kokoro v1.0 and its native `jf_alpha` preset, Apache 2.0. The installer can reuse the standard Kokoro model and bank after hashing both assets. [Voice catalog](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md) |
| Mandarin | Hexgrad Kokoro v1.1-zh, initialized from Kokoro v1.0 with Chinese speech contributed by LongMaoData. Hearwire uses ONNX Community's conversion, vocabulary and native female `zf_001` style, Apache 2.0. [Original model and sample](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) · [ONNX export](https://huggingface.co/onnx-community/Kokoro-82M-v1.1-zh-ONNX) |
| Chinese and Japanese text | Hexgrad Misaki, Apache 2.0, including the native frontends and packaged US pronunciation lexicons. Japanese uses Misaki's Cutlet frontend with Fugashi (MIT and BSD-3-Clause) and UniDic Lite (dictionary BSD option). [Misaki](https://github.com/hexgrad/misaki) · [Fugashi](https://github.com/polm/fugashi) · [UniDic Lite licenses](https://github.com/polm/unidic-lite#license) |
| Shared multilingual recognition | OpenAI Whisper large-v3-turbo, MIT, converted to CTranslate2 by Mobius Labs. [Whisper](https://huggingface.co/openai/whisper-large-v3-turbo) · [Conversion](https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo) |
| English recognition | OpenAI Whisper small.en, MIT, converted to CTranslate2 by SYSTRAN. [Conversion](https://huggingface.co/Systran/faster-whisper-small.en) |

Japanese and Mandarin dependencies install from the pinned, hash-checked `locales/install.lock` and `locales/ja.lock` or `locales/zh.lock` with uv or pip. The build tools are locked too. Upstream UniDic Lite and Jieba ship as source distributions. This install path uses Fugashi and UniDic instead of compiling Open JTalk.

## Python distributions

This inventory covers the third-party entries in `uv.lock`, including optional and build groups. License information comes from pinned releases and upstream texts where package metadata is incomplete. PyTorch’s Linux builds come from the [PyTorch CPU index](https://download.pytorch.org/whl/cpu).

Hearwire obtains these packages from their upstream registries. Their wheels can carry native libraries and additional platform-specific notices. The espeakng-loader wrapper is MIT, its eSpeak NG engine is GPL-3.0-or-later, and phonemizer is GPL-3.0-or-later. PyAV can include FFmpeg, soundfile wheels can include libsndfile, and sounddevice wheels can include PortAudio. Follow package-provided licenses for the actual binaries if distributing a bundle. [eSpeak NG](https://github.com/espeak-ng/espeak-ng/blob/master/COPYING) · [FFmpeg](https://ffmpeg.org/legal.html) · [libsndfile](https://github.com/libsndfile/libsndfile/blob/master/COPYING) · [PortAudio](https://github.com/PortAudio/portaudio/blob/master/LICENSE.txt)

| Distribution | Version | License |
| --- | --- | --- |
| [addict](https://pypi.org/project/addict/2.4.0/) | 2.4.0 | MIT |
| [annotated-doc](https://pypi.org/project/annotated-doc/0.0.7/) | 0.0.7 | MIT |
| [annotated-types](https://pypi.org/project/annotated-types/0.8.0/) | 0.8.0 | MIT |
| [anyio](https://pypi.org/project/anyio/4.16.0/) | 4.16.0 | MIT |
| [attrs](https://pypi.org/project/attrs/26.1.0/) | 26.1.0 | MIT |
| [av](https://pypi.org/project/av/19.0.2/) | 19.0.2 | BSD-3-Clause |
| [certifi](https://pypi.org/project/certifi/2026.11.20/) | 2026.11.20 | Mozilla Public License 2.0 (MPL 2.0) |
| [cffi](https://pypi.org/project/cffi/2.1.1/) | 2.1.1 | MIT-0 |
| [charset-normalizer](https://pypi.org/project/charset-normalizer/3.5.2/) | 3.5.2 | MIT |
| [click](https://pypi.org/project/click/8.5.1/) | 8.5.1 | BSD-3-Clause |
| [cloudpickle](https://pypi.org/project/cloudpickle/3.1.3/) | 3.1.3 | BSD-3-Clause |
| [cn2an](https://pypi.org/project/cn2an/0.5.24/) | 0.5.24 | MIT |
| [colorama](https://pypi.org/project/colorama/0.4.6/) | 0.4.6 | BSD-3-Clause |
| [comtypes](https://pypi.org/project/comtypes/1.5.0/) | 1.5.0 | MIT |
| [cryptography](https://pypi.org/project/cryptography/50.0.2/) | 50.0.2 | Apache-2.0 OR BSD-3-Clause |
| [ctranslate2](https://pypi.org/project/ctranslate2/4.9.0/) | 4.9.0 | MIT |
| [dlinfo](https://pypi.org/project/dlinfo/2.0.0/) | 2.0.0 | MIT |
| [einops](https://pypi.org/project/einops/0.8.2/) | 0.8.2 | MIT License |
| [espeakng-loader](https://pypi.org/project/espeakng-loader/0.2.4/) | 0.2.4 | MIT (bundled engine GPL-3.0-or-later) |
| [fastapi](https://pypi.org/project/fastapi/0.165.0/) | 0.165.0 | MIT |
| [faster-whisper](https://pypi.org/project/faster-whisper/1.2.1/) | 1.2.1 | MIT License |
| [filelock](https://pypi.org/project/filelock/4.2.12/) | 4.2.12 | MIT |
| [flatbuffers](https://pypi.org/project/flatbuffers/25.12.19/) | 25.12.19 | Apache Software License |
| [fsspec](https://pypi.org/project/fsspec/2026.9.0/) | 2026.9.0 | BSD-3-Clause |
| [fugashi](https://pypi.org/project/fugashi/1.5.2/) | 1.5.2 | MIT AND BSD-3-Clause |
| [h11](https://pypi.org/project/h11/0.16.0/) | 0.16.0 | MIT License |
| [hf-xet](https://pypi.org/project/hf-xet/1.8.0/) | 1.8.0 | Apache-2.0 |
| [httpcore2](https://pypi.org/project/httpcore2/2.16.2/) | 2.16.2 | BSD-3-Clause |
| [httpx2](https://pypi.org/project/httpx2/2.16.2/) | 2.16.2 | BSD-3-Clause |
| [huggingface_hub](https://pypi.org/project/huggingface-hub/2.4.0/) | 2.4.0 | Apache Software License |
| [idna](https://pypi.org/project/idna/3.20/) | 3.20 | BSD-3-Clause |
| [iniconfig](https://pypi.org/project/iniconfig/2.3.1/) | 2.3.1 | MIT |
| [jaconv](https://pypi.org/project/jaconv/0.4.1/) | 0.4.1 | MIT |
| [jieba](https://pypi.org/project/jieba/0.42.1/) | 0.42.1 | MIT |
| [Jinja2](https://pypi.org/project/jinja2/3.1.6/) | 3.1.6 | BSD-3-Clause |
| [joblib](https://pypi.org/project/joblib/1.6.0/) | 1.6.0 | BSD-3-Clause |
| [kokoro-onnx](https://pypi.org/project/kokoro-onnx/0.6.1/) | 0.6.1 | MIT |
| [markdown-it-py](https://pypi.org/project/markdown-it-py/4.3.0/) | 4.3.0 | MIT License |
| [MarkupSafe](https://pypi.org/project/markupsafe/3.0.4/) | 3.0.4 | BSD-3-Clause |
| [mdurl](https://pypi.org/project/mdurl/0.1.2/) | 0.1.2 | MIT License |
| [misaki](https://pypi.org/project/misaki/0.9.4/) | 0.9.4 | Apache-2.0 |
| [mojimoji](https://pypi.org/project/mojimoji/0.0.13/) | 0.0.13 | Apache-2.0 |
| [mpmath](https://pypi.org/project/mpmath/1.3.0/) | 1.3.0 | BSD-3-Clause |
| [networkx](https://pypi.org/project/networkx/3.7/) | 3.7 | BSD-3-Clause |
| [numpy](https://pypi.org/project/numpy/2.5.5/) | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| [onnxruntime](https://pypi.org/project/onnxruntime/1.32.0/) | 1.32.0 | MIT License |
| [opentelemetry-api](https://pypi.org/project/opentelemetry-api/1.45.2/) | 1.45.2 | Apache-2.0 |
| [ordered-set](https://pypi.org/project/ordered-set/4.1.0/) | 4.1.0 | MIT |
| [packaging](https://pypi.org/project/packaging/26.3/) | 26.3 | Apache-2.0 OR BSD-2-Clause |
| [phonemizer](https://pypi.org/project/phonemizer/3.6.0/) | 3.6.0 | GNU General Public License v3 or later (GPLv3+) |
| [pillow](https://pypi.org/project/pillow/13.0.0/) | 13.0.0 | MIT-CMU |
| [pluggy](https://pypi.org/project/pluggy/1.7.0/) | 1.7.0 | MIT License |
| [pocket-tts](https://pypi.org/project/pocket-tts/4.0.1/) | 4.0.1 | MIT |
| [proces](https://pypi.org/project/proces/0.1.7/) | 0.1.7 | MIT |
| [protobuf](https://pypi.org/project/protobuf/7.36.2/) | 7.36.2 | 3-Clause BSD License |
| [psutil](https://pypi.org/project/psutil/7.2.2/) | 7.2.2 | BSD-3-Clause |
| [pycaw](https://pypi.org/project/pycaw/20260927/) | 20260927 | MIT |
| [pycparser](https://pypi.org/project/pycparser/3.12/) | 3.12 | BSD-3-Clause |
| [pydantic](https://pypi.org/project/pydantic/2.14.4/) | 2.14.4 | MIT |
| [pydantic_core](https://pypi.org/project/pydantic-core/2.50.5/) | 2.50.5 | MIT |
| [Pygments](https://pypi.org/project/pygments/2.21.0/) | 2.21.0 | BSD-2-Clause |
| [pypinyin](https://pypi.org/project/pypinyin/0.55.0/) | 0.55.0 | MIT |
| [pypinyin-dict](https://pypi.org/project/pypinyin-dict/0.9.0/) | 0.9.0 | MIT |
| [pytest](https://pypi.org/project/pytest/9.2.0/) | 9.2.0 | MIT |
| [python-multipart](https://pypi.org/project/python-multipart/0.0.34/) | 0.0.34 | Apache-2.0 |
| [PyYAML](https://pypi.org/project/pyyaml/6.0.4/) | 6.0.4 | MIT License |
| [qrcode](https://github.com/lincolnloop/python-qrcode/blob/v8.2/LICENSE) | 8.2 | BSD-3-Clause, with MIT notice for upstream QR code logic |
| [regex](https://pypi.org/project/regex/2026.11.19/) | 2026.11.19 | Apache-2.0 AND CNRI-Python |
| [requests](https://pypi.org/project/requests/2.34.2/) | 2.34.2 | Apache Software License |
| [rich](https://pypi.org/project/rich/15.0.0/) | 15.0.0 | MIT License |
| [safetensors](https://pypi.org/project/safetensors/0.8.0/) | 0.8.0 | Apache Software License |
| [scipy](https://pypi.org/project/scipy/1.18.1/) | 1.18.1 | BSD-3-Clause, plus notices for bundled native libraries |
| [sentencepiece](https://pypi.org/project/sentencepiece/0.2.3/) | 0.2.3 | Apache-2.0 |
| [setuptools](https://pypi.org/project/setuptools/84.2.1/) | 84.2.1 | MIT |
| [shellingham](https://pypi.org/project/shellingham/1.5.4/) | 1.5.4 | ISC License (ISCL) |
| [sherpa-onnx](https://pypi.org/project/sherpa-onnx/1.12.29/) | 1.12.29 | Apache-2.0 |
| [sounddevice](https://pypi.org/project/sounddevice/0.5.6/) | 0.5.6 | MIT |
| [soundfile](https://pypi.org/project/soundfile/0.14.0/) | 0.14.0 | BSD-3-Clause |
| [starlette](https://pypi.org/project/starlette/1.10.0/) | 1.10.0 | BSD-3-Clause |
| [sympy](https://pypi.org/project/sympy/1.14.0/) | 1.14.0 | BSD-3-Clause |
| [tokenizers](https://pypi.org/project/tokenizers/0.23.3/) | 0.23.3 | Apache Software License |
| [torch](https://pypi.org/project/torch/2.15.0/) | 2.15.0 | Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND ISC AND MIT AND Zlib |
| [torch](https://download.pytorch.org/whl/cpu/torch/) | 2.15.0+cpu | Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND ISC AND MIT AND Zlib |
| [tqdm](https://pypi.org/project/tqdm/4.70.1/) | 4.70.1 | MPL-2.0 AND MIT |
| [truststore](https://pypi.org/project/truststore/0.10.5/) | 0.10.5 | MIT |
| [typer](https://pypi.org/project/typer/0.29.2/) | 0.29.2 | MIT |
| [typing_extensions](https://pypi.org/project/typing-extensions/4.16.0/) | 4.16.0 | PSF-2.0 |
| [typing-inspection](https://pypi.org/project/typing-inspection/0.4.5/) | 0.4.5 | MIT |
| [unidic-lite](https://github.com/polm/unidic-lite#license) | 1.0.8 | MIT wrapper. Dictionary available under BSD, GPL or LGPL terms |
| [urllib3](https://pypi.org/project/urllib3/2.8.0/) | 2.8.0 | MIT |
| [uvicorn](https://pypi.org/project/uvicorn/0.54.0/) | 0.54.0 | BSD-3-Clause |
| [wheel](https://pypi.org/project/wheel/0.48.0/) | 0.48.0 | MIT |
