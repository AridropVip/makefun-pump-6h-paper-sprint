# NOTES

- Judul entry usulan: **Validated Momentum, Quick Exits**
- Repo GitHub usulan: `AridropVip/makefun-pump-6h-paper-sprint`
- Entrypoint: `main.py` (deliverables: main.ts or main.py)
- Deadline: 2026-12-19 00:10 WIB

## Spec ringkas
- Protokol `agent-fun/replay/v2`: NDJSON stdin (hello/batch/done), satu
  `{"type":"reply","seq":...,"orders":[...]}` per batch di stdout.
  Buy = {side, client_id, mint, quote_lamports, max_slippage_bps};
  sell = {side, client_id, mint, token_amount, max_slippage_bps}.
- Kapital 10 SOL, maks 5 posisi terbuka, maks 16 order/batch, order maks
  1% real reserves. Guardrail: round trip >=0.01 SOL di >=20 coin berbeda,
  max drawdown 50%, net PnL > 0 untuk hadiah.
- Strategi: lacak flow per mint (unique buyers, net buy volume, harga dari
  virtual reserves, real reserves, umur). Entry hanya coin tervalidasi:
  >=8 buyer unik (dilonggarkan bila aktivitas tertinggal jadwal menuju
  >=30 coin), harga 1,15x-6x dari awal dan tidak runtuh dari peak, real
  reserves 2-75 SOL, net flow positif, sell volume <=55% buy volume,
  creator belum menjual. Ukuran 0,08-0,30 SOL dibatasi cap 1% real
  reserves dan 8% cash, minimum 0,02 SOL.
- Exit: take-profit +45%, stop -22%, trailing setelah +25% lalu turun 18%
  dari peak, time stop 1200 slot, creator menjual, flow negatif, atau
  menjelang akhir window. Slippage buy 2000 bps, sell 3000 bps.
- Deterministik, stdlib saja, tanpa jaringan/secret.

## Validasi (simulasi lokal, draft sendiri)
Perintah: harness NDJSON sintetis buatan sendiri dijalankan ke
`python3 main.py` di folder draft: hello, batch create coin, batch 12
buyer unik harga naik 1,6x real reserves 20 SOL, batch fill buy + harga
naik ke +60% dari entry, batch kosong, done.
Hasil persis:
- Reply seq 0..3, satu per batch, urutan benar.
- Seq 1: satu order buy `quote_lamports=200000000` (0,2 SOL = cap 1% dari
  20 SOL, di atas floor 0,01 SOL), client_id `b-1`, slippage 2000.
- Seq 2: satu order sell seluruh `token_amount=4000000` (take-profit).
- Seq 0 dan 3: orders kosong. `pump simulation OK`.

## Hambatan
- Tidak menjalankan kit CLI/grade-local sesuai batas keamanan tugas, jadi
  skor dev window tidak terukur di sini; agen utama yang memverifikasi
  setelah init anchor/bundle/check. Strategi belum teruji di data replay
  asli, hanya simulasi protokol sintetis.
