# Deploy — เปิดให้ลูกค้าอัปคลังหลักสูตรเอง

Runbook สำหรับปล่อย `POST /agent/learner/index` ขึ้น droplet
ทำครั้งเดียว ประมาณ 15 นาที มีช่วงที่ผู้ช่วยตอบไม่ได้ราว 1–2 นาทีตอนรีสตาร์ตสแตก

สิ่งที่เปลี่ยนบน droplet มีอย่างเดียว: **คลังหลักสูตรย้ายจาก `./index` ไป `./catalogue`
ซึ่งเขียนได้** ส่วน `./index` ยังคง mount แบบ read-only เหมือนเดิม เพราะเป็นแผนที่
ฐานข้อมูลของลูกค้าทั้งก้อน — การอัปโหลดจึงเขียนได้เฉพาะคลังหลักสูตรเท่านั้น

---

## 0. ก่อนเริ่ม — เตรียมสองอย่าง

**ตัดสินใจเรื่อง URL** ตอนนี้ระบบอยู่ที่ `152.42.177.130.sslip.io` ซึ่งเป็นที่อยู่ชั่วคราว
เอกสารที่ส่งให้ลูกค้าจะถูกส่งต่อภายในองค์กรเขาและแก้ทีหลังยาก
**ถ้าจะย้ายไปโดเมนจริง ควรย้ายก่อนส่งมอบ** ไม่ใช่หลัง

---

## 1. รวมเข้า master

```bash
git checkout master && git merge --no-ff catalogue-self-service-upload
git push origin master
```

---

## 2. ขึ้น droplet และดึงโค้ด

```bash
ssh root@152.42.177.130
cd /opt/kai                  # ยืนยันแล้วจาก pre-flight 11 ก.ย. 2026
git pull
```

---

## 3. ตั้งค่า .env และ build — ยังไม่ดับอะไร

ทำก่อนดับสแตก เพราะ build ใช้เวลาหลายนาทีและไม่ต้องให้ผู้ช่วยดับระหว่างนั้น
(รันจริง 11 ก.ย. แล้วช่วงดับเหลือ 9 วินาที)

```bash
cd deploy/digitalocean
cp -n .env .env.before-catalogue-upload
```

สร้างกุญแจแล้วเขียนลง `.env` โดยไม่ให้ค่าโผล่บนหน้าจอ:

```bash
printf '
RAG_ADMIN_KEY=%s
' "$(openssl rand -hex 32)" >> .env
printf 'RAG_LEARNER_TENANT=1
' >> .env
```

`RAG_LEARNER_TENANT` **ต้องใส่** ก่อนส่งกุญแจให้ใคร ไม่งั้น export
ของบริษัทอื่นจะติดตั้งทับได้เงียบๆ อ่านกุญแจตอนจะส่งอีเมลด้วย:

```bash
grep '^RAG_ADMIN_KEY=' .env
```

แล้ว build:

```bash
docker compose build agent
```

---

## 4. ดับ ย้ายไฟล์ เปิด — ช่วงที่ผู้ช่วยดับ

ย้ายตอนสแตกดับ ไม่งั้นไฟล์ถูกเปิดค้างอยู่

```bash
docker compose down
mkdir -p catalogue
mv index/learner-index.sqlite       catalogue/ 2>/dev/null || true
mv index/learner-build-report.json  catalogue/ 2>/dev/null || true
ls -la catalogue/
docker compose up -d
```

ถ้า `catalogue/learner-index.sqlite` ไม่ขึ้นมา แปลว่า droplet นี้ยังไม่เคยมีคลังหลักสูตร
ให้ seed ตามข้อ 6

---

## 5. ต่อ proxy กลับ — ข้ามไม่ได้

**`docker compose down` ทำให้ container หลุดจาก network ของ Caddy**
สแตกนี้เผยแพร่ผ่าน proxy ที่อยู่คนละ compose stack (`work-plane_default`)
ซึ่งถูกต่อเข้ามาทีหลังด้วย `attach-to-proxy.sh` พอ `down` ลบ network ของตัวเอง
container ที่ `up` ขึ้นมาใหม่จะเกาะแค่ network ตัวเอง

อาการคือ **`localhost:18082` ตอบ 200 แต่ URL สาธารณะเงียบสนิท** ซึ่งหลอกมาก
เพราะ `docker compose ps` บอกว่า healthy ทั้งคู่

เจอจริงตอน deploy 11 ก.ย. ทำให้ URL ที่ลูกค้าเรียกดับไปสองสามนาที

```bash
sh attach-to-proxy.sh
```

สคริปต์นี้รันซ้ำได้ ไม่แตะ site อื่นอีกสี่สิบกว่าตัว และ `caddy reload`
ไม่ใช่ restart

---

## 6. Seed คลัง (เฉพาะกรณีข้อ 4 ไม่มีไฟล์)

```bash
docker compose run --rm \
  -v "$PWD/catalogue:/catalogue" \
  -v "/path/to/lms-agent-knowledge-company-1.json:/export.json:ro" \
  agent python -m ingest.learner /export.json \
  --index /catalogue/learner-index.sqlite \
  --report /catalogue/learner-build-report.json
docker compose restart agent
```

---

## 7. ตรวจก่อนส่งมอบ — ทั้ง 7 ข้อต้องผ่าน

```bash
export H=https://152.42.177.130.sslip.io/agent
export K='วางค่า RAG_ADMIN_KEY ตรงนี้'
```

**1) คลังให้บริการอยู่จริง**

```bash
curl -s $H/learner/health | python3 -m json.tool | head -5
```
คาดหวัง `"ok": true` และจำนวน `chunks` ตรงกับที่ seed ไว้

**2) endpoint อัปโหลดเปิดแล้ว**

```bash
curl -s $H/learner/index -H "X-Admin-Key: $K" | python3 -m json.tool | head -12
```
คาดหวัง `"uploads_enabled": true` และ `"tenant": "1"`

**3) กุญแจผิดเข้าไม่ได้**

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST $H/learner/index \
  -H "X-Admin-Key: wrong" -d '{}'
```
คาดหวัง `401`

**4) กุญแจที่ใช้ถามคำถาม อัปคลังไม่ได้**

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST $H/learner/index \
  -H "X-Agent-Key: $RAG_API_KEY" -d '{}'
```
คาดหวัง `401` — ถ้าได้อย่างอื่นคือตั้ง `RAG_ADMIN_KEY` ผิด **หยุดแล้วแก้ก่อน**

**5) อัปจริงหนึ่งครั้งด้วย export ชุดล่าสุด**

```bash
curl -s -X POST $H/learner/index -H "X-Admin-Key: $K" \
  -H "Content-Type: application/json" \
  -H "X-Export-Filename: lms-agent-knowledge-company-1.json" \
  --data-binary @lms-agent-knowledge-company-1.json | python3 -m json.tool
```
คาดหวัง `"ok": true` และ `build.courses` ตรงกับจำนวนหลักสูตรจริงในระบบลูกค้า

**6) สิทธิ์เขียนไฟล์ถูกต้อง — ข้อที่พิสูจน์ว่าฟีเจอร์นี้ปลอดภัย**

```bash
CID=$(docker compose ps -q agent)
docker exec $CID sh -c 'touch /catalogue/.w && echo "catalogue: เขียนได้ (ถูก)" && rm -f /catalogue/.w'
docker exec $CID sh -c 'touch /index/.w 2>/dev/null && echo "index: เขียนได้ (ผิด!)" || echo "index: เขียนไม่ได้ (ถูก)"'
```

`/catalogue` ต้องเขียนได้และ `/index` ต้องเขียนไม่ได้ ถ้า `/index` เขียนได้แปลว่า
mount ผิดและการอัปโหลดเอื้อมถึงคลังฐานข้อมูลของลูกค้าได้ **หยุดทันที**

**7) ผู้ช่วยยังตอบคำถามผู้เรียนได้จริง**

```bash
curl -s --max-time 60 -X POST $H/learner/ask -H "X-Agent-Key: $RAG_API_KEY"   -H "Content-Type: application/json" -d '{"question":"มีหลักสูตรอะไรบ้าง"}'
```

ข้อนี้เป็นข้อเดียวที่เรียกโมเดลจริง จึงเป็นข้อเดียวที่บอกว่าทั้งเส้นทางใช้ได้

**8) มีชุดให้ย้อนกลับ**

```bash
curl -s $H/learner/index -H "X-Admin-Key: $K" \
 | python3 -c "import json,sys; [print(t['name'], 'base' if t['base'] else '') for t in json.load(sys.stdin)['rollback_targets']]"
```
คาดหวังอย่างน้อย 2 รายการ

---

## 8. ส่งมอบ

ส่งอีเมลฉบับเดียว แนบ 2 ไฟล์ และใส่ 2 ค่านี้ในตัวอีเมล **ไม่ใช่ในไฟล์**

| | |
|---|---|
| ไฟล์แนบ | `indorama-rag/HANDOVER-CATALOGUE-UPLOAD.md` และ `indorama-rag/API.md` |
| ในตัวอีเมล | URL: `https://152.42.177.130.sslip.io/agent` |
| | `X-Admin-Key`: ค่าที่สร้างไว้ |

เหตุผลที่กุญแจไม่อยู่ในไฟล์: เอกสารจะถูกส่งต่อภายในองค์กรเขา
ซึ่งขัดกับที่เราเตือนเขาเองว่าอย่าให้กุญแจหลุด

---

## ถ้าต้องย้อนกลับทั้งรีลีส

การเปลี่ยนแปลงนี้ไม่แตะข้อมูลเดิม ย้อนได้ด้วยการกลับ commit แล้วย้ายไฟล์คืน

```bash
docker compose down
mv catalogue/learner-index.sqlite index/
# 7b37125 คือ master ก่อนรีลีสนี้
git checkout 7b37125 -- deploy/digitalocean/docker-compose.yml
docker compose up -d
```

คลังที่ลูกค้าอัปไว้จะยังอยู่ใน `catalogue/` ไม่ถูกลบ
