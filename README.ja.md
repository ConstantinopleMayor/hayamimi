# hayamimi (早耳)

[![tests](https://github.com/ConstantinopleMayor/hayamimi/actions/workflows/test.yml/badge.svg)](https://github.com/ConstantinopleMayor/hayamimi/actions/workflows/test.yml) [![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE) [![release](https://img.shields.io/github/v/release/ConstantinopleMayor/hayamimi)](https://github.com/ConstantinopleMayor/hayamimi/releases)

**CPUだけで動くリアルタイム多言語音声認識。** GPUもクラウドAPIも使わず、メモリ2GB未満で、
ライブ字幕からデスクトップ字幕ウィンドウ、ブラウザダッシュボード、話者ラベル、翻訳字幕まで動きます。

English README is at [README.en.md](README.en.md). 中文版は [README.md](README.md)。

名前の「早耳」は、情報を聞きつけるのが早い人のこと。このツールも耳が早く、
話している最中から字幕が出て、話し終えると**約100ms**で確定します。

## なぜ作ったか

CPUだけでリアルタイム音声認識をやろうとすると、普通はWhisperのような汎用モデルを1つ選び、
その精度で我慢することになります。hayamimiは発想を変えて、発話ごとに言語を判定し、
その言語がいちばん得意なモデルに振り分けます。モデルはすべてINT8量子化のONNX形式で、
[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)の上で動くため、PyTorchもCUDAも要りません。

実際のテレビ放送の日本語音声で測ると、この方式で**CER 5.8%**が出ます（`docs/SCORECARD.md`）。
同じ音声で`whisper-large-v3-turbo`は13.8%なので、誤りは半分以下。速度は6コアの
デスクトップCPUで実時間の10〜50倍です。

## 機能

| 機能 | 内容 |
|---|---|
| 5ルート言語カタログ | 日/中/韓/広東語/英+欧州24言語をそれぞれ最適な専用モデルへ。それ以外（約1600言語）はMeta Omnilingual ASRにフォールバック |
| 速報字幕 | 発話中に約0.5秒ごとにドラフトテキストが更新される |
| 高速確定 | 話し終えてから約100msで確定文が出る（日本語。他言語は`docs/GOALS.md`参照） |
| 二段パス補正 | 2秒の無音後、直近の発話群を一括再デコードし高精度な「清書」トランスクリプトを生成（実放送ja CER 15.5%→12.0%） |
| 話者ラベル | `--speakers`でCAM++話者埋め込みを使いS1/S2/...とタグ付け（ターンテイキング方式、フル話者分離ではない） |
| ローカル翻訳 | `--translate en,zh,ko,es,...`で日本語行をリアルタイム翻訳（en=FuguMT、その他=M2M-100。zh/ko/esは品質を実測済み、詳細は`docs/TRANSLATE_M2M.md`） |
| API 翻訳 | `--translate api:zh,api:en,...`（または`api`）で認識行をOpenAI互換エンドポイント（Ollama / LM Studio / OpenAI / vLLM / SiliconFlow等）へ送信し、**任意の源言語**を翻訳 |
| ホットワード/置換辞書 | `--hotwords`で固有名詞認識を強化（現状jaルートには効果なし。既知の制限を参照）、`--replace`は事後の検索置換でどのルートでも有効 |
| OBSオーバーレイ+ダッシュボード | `--serve`でローカルHTTPサーバーを起動、ブラウザソースオーバーレイとライブダッシュボードを提供 |
| デスクトップ字幕ウィンドウ | 独立したElectronアプリ（`desktop-subtitle/`）：透過・最前面・クリックスルー・固定行数表示・設定パネル（モデル固定 / 翻訳API / 思考モード） |
| ネットワーク音声入力 | `--input ws`でWebSocket経由のマイク音声（スマホ、ESP32/スタックチャン等）を受け付け、同じパイプラインで処理 |
| PC再生音声ループバック | `--input speaker`でPCから鳴っている音声を文字起こし（WASAPIループバック、Windowsのみ）。`--input mix`でマイクと合成 |
| メモリ上限管理 | LRUモデル退避で常駐モデルを上限内（既定<2GB）に制御 |
| CPUのみ | すべてのモデルがsherpa-onnx経由の量子化ONNXとして動作。GPU・PyTorch不要 |

## デモUI

`--serve`を付けるとローカルサーバーが立ち、ブラウザから3つのページを開けます。

- **`http://localhost:8833/dashboard`**: ライブダッシュボード。発話中のテキスト、
  確定した行（言語バッジと話者、行ごとの応答時間つき）、その下に翻訳、右側に清書版の
  トランスクリプトが流れます。
- **`http://localhost:8833/`**: OBS用のシンプルなオーバーレイ。`?show=final` / `?show=partial`
  を付けるとどちらか片方だけになるので、OBS上で別ソースとして自由に配置できます。
- **`http://localhost:8833/transcript`**: 清書トランスクリプトだけを流すページ。

![dashboard](docs/images/dashboard.png)

## 動作環境

- **OS**: Windows 10/11（主要開発・検証環境）。macOS/Linuxもランタイムはクロスプラットフォームですが、CIでの実機通し検証は未実施です。
- **Python**: 3.11–3.12（64bit）
- **ディスク**: フルモデル約 **4.1GB** / `--minimal` 約 **1.1GB**
- **メモリ**: 常駐 <2GB（`--max-resident 3`既定；`--max-resident 2`で約1.35GB）
- **Node.js**: デスクトップ字幕ウィンドウを自前でビルドする場合のみ必要（Release配布版なら不要）

## クイックスタート

```bash
git clone https://github.com/ConstantinopleMayor/hayamimi.git
cd hayamimi

python -m venv .venv

# Windows
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python scripts\download_models.py

# macOS / Linux
.venv/bin/pip install -r requirements.txt
.venv/bin/python scripts/download_models.py

# マイクからリアルタイム認識
.venv\Scripts\python scripts\realtime_transcribe.py

# PC再生音声（通話・動画など）を文字起こし -- Windowsのみ
.venv\Scripts\python scripts\realtime_transcribe.py --input speaker

# マイク + PC再生音声（会議メモ向け）
.venv\Scripts\python scripts\realtime_transcribe.py --input mix

# ダッシュボード + OBSオーバーレイ付き
.venv\Scripts\python scripts\realtime_transcribe.py --serve
# -> ブラウザで http://localhost:8833/dashboard を開く
```

`scripts/download_models.py`は約4.1GB分のモデル（オプションのParakeet jaとParakeet TDT v2を含む）を
`models/`（git管理外）にダウンロードします。`--minimal`を付けると日本語と英語コアだけの
約1.1GB構成になります（ReazonSpeech、whisper-tiny、Silero VAD、日本語句読点）。
各モデルのライセンスは`THIRD_PARTY_NOTICES.md`にまとめてあります。

Windowsでは **`desktop-subtitle\启动早耳.bat`** をダブルクリックしてサーバーと字幕ウィンドウを一括起動、
**`desktop-subtitle\停止早耳.bat`** で一括停止することもできます。ログは
`%TEMP%\hayamimi-serve.log` / `hayamimi-serve.err.log` に出力されます。

**中国語ルーティング**: `asr_engine.py`は`zh`を`sherpa-onnx-paraformer-zh-2024-03-09`（普通話のzh+enバイリンガル版、vocab8358）にルーティングします。
後処理は CJK漢数字ITN（`itn_cjk.py`）→ 句読点復元（`punct_zh.py`、CT-Transformer int8）→ `--replace`（中国語数字・ASCIIスペース正規化含む）の順で実行されます。

## デスクトップ字幕ウィンドウ (`desktop-subtitle/`)

![desktop subtitle](docs/images/desktop-subtitle.png)

OBS不要でデスクトップ上に直接ライブ字幕を重ねる透過・最前面ウィンドウです。
既定では翻訳オフ（ボタンで `ZH / EN / KO / OFF` 切り替え）、原文＋訳文の2行固定ビューポート表示（超過分は内側でスクロール）。

**一番簡単な使い方（Node.js不要）**:

1. [GitHub Releases](https://github.com/ConstantinopleMayor/hayamimi/releases) から
   `hayamimi-subtitle-0.4.1-win-x64.7z`（`.zip`も同梱）をダウンロード
2. ソースフォルダ内の `desktop-subtitle\` 直下に**すべて展開**（ネストさせたりexe単体をコピーしないこと）
3. `desktop-subtitle\早耳字幕.exe` をダブルクリック

起動時に `http://127.0.0.1:8833/` を確認し、サーバーが起動していなければ自動でバックグラウンド起動します
（すでに起動済みの場合はそのまま接続）。ウィンドウを閉じる（✕ / パネルの「退出字幕窗」）と、
**このウィンドウ自身が起動したサーバーだけ**を停止します（外部起動したサーバーは維持されます）。

**自前ビルド（Node.jsが必要）**:

```bash
cd desktop-subtitle
npm install
npm run dist
```

`dist/hayamimi-subtitle-0.4.1-win-x64.7z` と内部 `.zip` を生成し、`desktop-subtitle\` 直下にフラット配置します。

**主な操作**:

| 操作 | 内容 |
|---|---|
| 鍵アイコン | クリックスルー切替（ドラッグ可能 / 透過クリック） |
| ピンアイコン | タイトルバー自動非表示のオン/オフ（ピン留めで常時表示） |
| 歯車アイコン | 設定パネルを開く/閉じる |
| ZH / EN / KO / OFF | 翻訳先言語の切替 |
| マイク / スピーカー / 両方 | 音声入力元の切替（切替時はエンジン再起動、約15〜30秒。スピーカー/両方ともWindowsのみ） |
| API / 本地 | 翻訳チャネルの切替（OpenAI互換API / ローカルモデル） |
| 双语 / 译文 | 表示モード切替（原文＋訳文 / 訳文のみ） |
| 上部スライダー | 背景カード不透明度（0–60%）；幅・表示行数はウィンドウ端ドラッグで調整 |
| `Ctrl+Alt+D` / `Ctrl+Alt+L` / `Ctrl+Alt+S` / `Ctrl+Alt+B` | クリックスルー / 言語 / 設定パネル / タイトルバー常駐 |

**設定パネル**（歯車アイコンで開閉、`Esc` / ✕ で閉じる）:

![settings panel](docs/images/settings-panel.png)

- **字幕スタイル**: フォントサイズ9段階、表示行数1–6行（原文・訳文共通）、フォント12種、太字、影・細縁取り・重墨縁取り、文字不透明度
- **翻訳**: 目標言語、チャネル（ローカルモデル / OpenAI API）、表示モード
- **翻訳API（OpenAI互換）**: Base URL / モデル / APIキーを入力し「保存并测试」で疎通確認してからプロジェクトルートの `openai_translate.json` にマージ保存（再起動不要で即反映）。`enable_thinking` の3状態（既定＝送信しない / オン / オフ）と文脈翻訳（`context_n`）のトグルにも対応
- **認識モデル**: 自動切替（whisper-tiny判定 + SenseVoice確認；日本語は既定で **ReazonSpeech**）、または単一モデル固定（`Paraformer` / `ReazonSpeech` / `Parakeet ja` / `Parakeet v2` / `SenseVoice` / `Parakeet v3` / `Omnilingual`）。固定すると他のモデルとLIDを解放し約1.4GBメモリを節約できます。選択はプロジェクトルートの `lid_mode.json` に保存されます。
- **背景とウィンドウ**: 背景不透明度プリセット、クリックスルー

## 翻訳設定 & 実行時ホットスイッチ

- **ローカルモデル**: `--translate zh` / `en` / `ko` / ...（日本語ソースのみ。`en` は FuguMT、他は M2M-100）。
- **OpenAI互換API**: `api:` プレフィックスで任意の源言語を翻訳。設定パネルからの保存を推奨しますが、
  `openai_translate.example.json` を `openai_translate.json` にコピーして手動設定することもできます。

サーバー稼働中に再起動なしで切り替える方法:

1. **コンソール入力**: `translate en,zh,ko` / `translate api:zh` / `translate off` / `quit`
2. **HTTP API**: `POST /api/translate`（例: `{"langs": "api:zh"}` / `{"langs": ""}`）。毎回 `openai_translate.json` を再読み込みします。

## ネットワーク音声入力 & スピーカー出力ループバック

```bash
# WebSocket受信（スマホ / ESP32 等）
.venv\Scripts\python scripts\realtime_transcribe.py --input ws --serve
# -> ws://<host>:8766/ingest にJSONハンドシェイク後、pcm_s16le バイナリを送信
```

`--input speaker` / `--input mix` は `soundcard` の WASAPI ループバックを使用（Windowsのみ）。
エコーキャンセルは無いため、通話時はヘッドホンの使用を推奨します。

## CLIリファレンス

主要フラグ（`scripts/realtime_transcribe.py`）:

| フラグ | 既定値 | 説明 |
|---|---|---|
| `--wav PATH` | マイク入力 | 16kHzモノラルWAVファイルからストリーミングをシミュレート |
| `--no-realtime` | オフ | `--wav`使用時、チャンク間でスリープしない |
| `--input {mic,wav,ws,speaker,mix}` | mic | 音声入力元 |
| `--mic-device NAME` / `--speaker-device NAME` | システム既定 | デバイス名の部分一致指定 |
| `--list-audio-devices` | オフ | 音声デバイス一覧を表示して終了 |
| `--ws-host HOST` / `--ws-port PORT` | `0.0.0.0` / `8766` | `--input ws` の待受設定 |
| `--threads N` | 4 | モデルごとの推論スレッド数 |
| `--en-tier {v2,v3}` | v2 | 英語ルーティングモデル（既定v2、v3は欧州多言語モデル） |
| `--serve [PORT]` | オフ、8833 | ダッシュボード+OBSオーバーレイを配信 |
| `--translate [LANGS]` | オフ | カンマ区切り目標言語（`api:`でOpenAI互換API） |
| `--speakers` | オフ | 話者ID（S1, S2, ...）を付与 |
| `--hotwords PATH` / `--replace PATH` | なし | ホットワード（jaルートでは現在無効）/ 置換辞書 |

デスクトップ字幕ウィンドウ（`desktop-subtitle/main.js` / `早耳字幕.exe`）は別フラグ（`--url`, `--size`, `--rows`, `--bg`, `--mode`, `--lang`, `--bold`, `--text-shadow`, `--text-stroke`, `--text-ink`, `--text-opacity`等）を受け付けます。
バックエンドの完全な一覧は `scripts/realtime_transcribe.py --help` を参照してください。

## アーキテクチャ

```
                          ┌─────────────┐
  マイク/wav/speaker ──▶ │ Silero VAD  │  0.35秒終端検出 + 1.0秒プリロール
                          └──────┬──────┘
                                 │ 発話セグメント
                                 ▼
                   ┌───────────────────────────┐
                   │ whisper-tiny 言語判定       │  セグメント受信中の最初の
                   │ (+ 文字種仲裁)              │  約4秒間で実行
                   └─────────────┬─────────────┘
                                 │ 言語タグ
                 ┌───────────────┼────────────────┬─────────────┬──────────────┐
                 ▼               ▼                ▼             ▼              ▼
             ┌───────┐      ┌──────────┐      ┌──────────┐  ┌──────────┐   ┌───────────┐
             │  ja   │      │    zh    │      │  ko/yue  │  │ en + 24  │   │   約1600  │
             │Reazon │      │Paraformer│      │SenseVoice│  │ 欧州言語  │   │   その他  │
             │Speech │      │   -zh    │      │  small   │  │ Parakeet │   │Omnilingual│
             └───┬───┘      └────┬─────┘      └────┬─────┘  └────┬─────┘   └─────┬─────┘
                 └───────────────┴─────────────────┴─────────────┴───────────────┘
                                                │
                    速報字幕（約0.5秒ごと）        │   確定（発話終了から約0.1秒）
                     ◀───────────────────────────┴───────────────────────▶
                                                │
                          ┌─────────────────────┼─────────────────────┐
                          ▼                     ▼                     ▼
                 ┌────────────────┐   ┌──────────────────┐   ┌────────────────┐
                 │ 句読点復元       │   │ 話者ラベリング      │   │  翻訳           │
                 │ (ja/zh restore)│   │ (CAM++, --speakers)│   │ (ローカル/API)   │
                 └────────────────┘   └──────────────────┘   └────────────────┘
                                                │
                       2秒無音: 直近の発話群を一括再デコード（二段パス補正）
                                                │
                                                ▼
                    ダッシュボード / OBSオーバーレイ / デスクトップ字幕ウィンドウ
```

モデル上限（`--max-resident`）を超えると長く使っていないモデルからLRU退避します。
自動モードの日本語は ReazonSpeech（`rz`）で、Parakeet ja（`pja`）は設定パネルから手動選択可能です（ReazonSpeech欠落時のフォールバックとしても動作）。

## 実測パフォーマンス

本番と同じ経路（言語判定→デコード→句読点付与）を実音声クリップ単位で採点した結果です。
`en`はWER、それ以外はCER。詳細は`docs/SCORECARD.md`にあります。

| 言語 | クリップ数 | LID正解率 | ルート | 平均誤り率 | 平均RTF |
|---|---|---|---|---|---|
| ja | 15 | 15/15 | ReazonSpeech | 7.5% | 0.071 |
| en | 15 | 15/15 | Parakeet v3 | 2.3% | 0.109 |
| zh | 12 | 12/12 | Paraformer-zh | 5.3% | 0.102 |
| ko | 12 | 12/12 | SenseVoice | 8.1% | 0.062 |
| yue | 12 | 12/12 | SenseVoice | 6.1% | 0.061 |

> 15本の実放送日本語A/B比較では、ReazonSpeech（`2025-01-17`）のmicro CERが **6.19%**（RTF 0.0216、RSS約196MB）で、
> Parakeet jaの **23.02%**（RTF 0.0585、RSS約710MB）を大きく上回ったため、自動モードの既定はReazonSpeechとしています。

## 既知の制限

- **1文の中に複数言語が混ざる発話には対応していません。**
- **効果音やBGM直後の短い発話は言語判定を外すことがあります**（`--lang-switch-guard` + `--lid-switch-confirm`で軽減）。
- **`--hotwords`は現状jaルート（ReazonSpeech）に効きません。** 固有名詞には`--replace`を使ってください。
- **同時に話す2人は分離できません**（ターン単位の話者ラベル）。
- **ローカル翻訳モデルは小型のため数値保持に限界があります**（`docs/TRANSLATE.md`、`docs/TRANSLATE_M2M.md`）。

## ライセンス

ソースコードはMITライセンスです（`LICENSE`）。モデルの重みはリポジトリに含まれず、
`scripts/download_models.py`が配布元から取得します（各ライセンスは`THIRD_PARTY_NOTICES.md`参照）。
日→英翻訳モデル（`mojicast-fugumt-ja-en-ct2`）のみ**CC BY-SA 4.0**のため、重みの再配布時は注意してください。

## クレジット

- [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)
- [ReazonSpeech](https://research.reazon.jp/)（Reazon Human Interaction Lab）
- [NVIDIA NeMo / Parakeet](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3)
- [Meta AI Omnilingual ASR](https://github.com/facebookresearch/omnilingual-asr)
- [FunASR / SenseVoice](https://github.com/FunAudioLLM/SenseVoice)（Alibaba DAMO Academy）
- [Mojicast](https://github.com/ishiki-emo/mojicast)（ishiki-emo）
- [Silero VAD](https://github.com/snakers4/silero-vad)
- [3D-Speaker](https://github.com/modelscope/3D-Speaker)（Alibaba DAMO Academy）
- [Kiwi](https://github.com/bab2min/kiwipiepy)

## Contributing

`CONTRIBUTING.md`を見てください。
