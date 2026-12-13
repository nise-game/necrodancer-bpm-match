# necrodancer-bpm-match

ローカル音楽フォルダを走査して BPM を推定し、Crypt of the NecroDancer の
各フロアのバニラ BPM に最も近い曲を割り当てて、Virt サントラ差し替え用の
リソースパックを生成するツール。

- 割り当ては全体最適 (同じ曲は原則1枠だけ。`--allow-reuse` で解除)
- 半分 / 倍テンポの曲も候補に入る (例: 70 BPM の曲を 140 の枠へ)
- 選ばれた曲はバニラ BPM・バニラ尺へタイムストレッチされるので、
  難易度と曲の長さはバニラ通り。beatmap は差し替えない
- 偏差が大きすぎる枠は空きのまま (バニラ曲が鳴る)。上限は `--max-deviation`

## 使い方

```sh
# まず割り当て表だけ見る
./necrodancer_bpm_match.py ~/Music --report-only

# パック生成 (既定の出力先 ./bpm-match)
./necrodancer_bpm_match.py ~/Music

# 別の顔ぶれが欲しいときは seed を変える
./necrodancer_bpm_match.py ~/Music --seed 2 --out ./bpm-match-2

# ゲームへ直接入れる
./necrodancer_bpm_match.py ~/Music --install-to ~/.steam/steam/steamapps/common/"Crypt of the NecroDancer"/mods
```

生成後はゲーム内で Customize > Resource Packs からパックを有効化し、
サウンドトラックを **Virt** に設定する。

対応形式: mp3 / ogg / flac / m4a / aac / opus / wav / webm / wma。
依存は ffmpeg (rubberband フィルタ入り) と ffprobe のみ。
numpy があれば解析が速くなる。解析結果は出力先の `.bpm-cache.json` に
キャッシュされるので、2回目以降は速い。

## 推定が外れたら

`assignment.md` で割り当てと推定 BPM・開始位置を確認できる。
外れている曲は overrides.json で上書きする:

```json
{
  "相対パス/曲名.mp3": {"bpm": 128.0, "start_sec": 3.75},
  "使いたくない曲.mp3": {"exclude": true}
}
```

```sh
./necrodancer_bpm_match.py ~/Music --overrides overrides.json
```

タグに BPM が入っている曲はタグ値を優先する (`--ignore-tag-bpm` で無効)。
開始位置は「最初の強いビート」に合わせる。イントロが長い曲や
ビートが弱い曲ではズレることがあるので、その場合は start_sec で直す。

## 注意

- 対象枠はロビー + Zone1〜5 + ゾーンボス5体。チュートリアル /
  トレーニング / ストーリーボスはバニラのまま
- Zone3 は Hot / Cold 両方に同じ曲が入る
- 曲が短い場合はループしてバニラ尺まで伸ばす
