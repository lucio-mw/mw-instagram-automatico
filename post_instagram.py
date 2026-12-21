#!/usr/bin/env python3
"""Publica no Instagram o próximo post de uma fila.

Uso:  python post_instagram.py auto         publica o que estiver vencido na agenda
      python post_instagram.py reels        publica o próximo reel agora (extra)
      python post_instagram.py carrosseis   publica o próximo carrossel agora (extra)

O agendador do GitHub atrasa e às vezes pula execuções, então o modo "auto"
roda a cada 15 minutos e confere a AGENDA: se um horário de hoje já passou (há
menos de JANELA_HORAS) e ainda não tem post registrado, publica agora.

Cada fila é uma pasta em posts/ com uma subpasta por post, já preparada pelo
sync_icloud.py:

  posts/carrosseis/<nome>/slide-01.jpg ... slide-NN.jpg + legenda.txt
  posts/reels/<nome>/video.mp4 + legenda.txt (+ capa.jpg opcional, capa da grade)

Os posts saem em ordem (número/data do começo do nome). Depois de publicado, a
subpasta é apagada e fica só um registro em posts/<fila>/publicados/<nome>.txt,
que o sync_icloud.py usa para marcar a pasta original no iCloud como postada.

A API exige que cada imagem e vídeo esteja numa URL pública: o Instagram baixa
os arquivos direto do raw.githubusercontent.com deste repositório (que por isso
é público), ou de MEDIA_BASE_URL se definida.

Variáveis de ambiente:
  IG_USER_ID        ID da conta do Instagram (padrão "me" = dona do token)
  IG_ACCESS_TOKEN   token de acesso de longa duração (obrigatória)
  IG_API_HOST       graph.instagram.com (padrão, Login do Instagram) ou graph.facebook.com
  IG_API_VERSION    padrão v23.0
  MEDIA_BASE_URL    opcional, ver acima
  DRY_RUN=1         mostra o que seria publicado sem publicar nada

Só usa a biblioteca padrão do Python (sem dependências).
"""

import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

ROOT = Path(__file__).resolve().parent
POSTS_DIR = ROOT / "posts"
CAPTION_FILE = "legenda.txt"
VIDEO_FILE = "video.mp4"
COVER_FILE = "capa.jpg"
IMAGE_EXTENSIONS = {".jpg", ".jpeg"}  # a API do Instagram só aceita JPEG
MAX_CAROUSEL = 10
QUEUES = ("carrosseis", "reels")
TIMEZONE = ZoneInfo("America/Sao_Paulo")
AGENDA = [
    ("07:30", "reels"), ("08:45", "reels"), ("10:00", "reels"), ("12:00", "carrosseis"),
    ("12:30", "reels"), ("15:00", "reels"), ("18:00", "reels"),
    # 18:30 (desde 16/12): carrossel datado do dia, se houver; senão, o próximo reel
    ("18:30", "carrosseis"), ("18:30", "reels"),
    ("19:30", "reels"), ("21:00", "reels"),
]
# Horários que só passam a valer numa data (8 reels por dia a partir de 30/11).
HORARIOS_A_PARTIR_DE = {
    "08:45": date(2026, 11, 30), "19:30": date(2026, 11, 30), "18:30": date(2026, 12, 16),
}
# Horários que deixam de valer depois de uma data (menos volume a partir de 16/12:
# 10:00, 18:30 e 21:00; o 07:30 de 16/12 fica para "À vista, cartão ou boleto").
HORARIOS_ATE = {
    "07:30": date(2026, 12, 16), "08:45": date(2026, 12, 15), "12:00": date(2026, 12, 15),
    "12:30": date(2026, 12, 15), "15:00": date(2026, 12, 15), "18:00": date(2026, 12, 15),
    "19:30": date(2026, 12, 15),
    # plano 23/12–05/01: 1 post por dia, só às 18:30
    "10:00": date(2026, 12, 22), "21:00": date(2026, 12, 22),
}
# A partir desta data o reel das 18:30 também só sai se tiver a data de hoje no nome:
# dia sem post marcado fica vazio (nada de reel atrasado ou cópia velha no lugar).
SO_DO_DIA_A_PARTIR_DE = date(2026, 12, 23)
JANELA_HORAS = 6  # depois disso um horário perdido é descartado
# Reels desses horários saem como "Reel de teste": só não seguidores veem, e o
# Instagram passa para a grade/seguidores sozinho se for bem (SS_PERFORMANCE).
TESTE_HORARIOS = {"12:30", "15:00"}


def env(name, default=None, required=False):
    value = os.environ.get(name, "").strip() or default
    if required and not value:
        sys.exit(f"Erro: defina a variável de ambiente {name}.")
    return value


def request(url, data=None):
    """Faz GET (data=None) ou POST form-encoded e devolve o JSON da resposta."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        sys.exit(f"Erro HTTP {e.code} em {url.split('?')[0]}:\n{detail}")


def sort_key(path):
    """Ordena pelo número do começo do nome (01, 02... 100) e depois pelo nome."""
    match = re.match(r"\d+", path.name)
    return (int(match.group()) if match else float("inf"), path.name)


def images_in(folder):
    return sorted(
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )


def post_date(folder):
    """Data do começo do nome (2026-10-22-tema), ou None se não houver."""
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})-", folder.name)
    return datetime(*map(int, match.groups())).date() if match else None


def next_post(queue_dir):
    """Próximo post da fila. Posts com data no nome não saem antes dessa data, e o
    post marcado para hoje tem prioridade sobre atrasados (ex.: "Natal Luz começa
    hoje" sai no dia certo mesmo que um dia anterior tenha falhado). Pastas com
    guardado.txt ficam paradas: apague o arquivo para devolvê-las à fila."""
    if not queue_dir.exists():
        return None
    today = datetime.now(TIMEZONE).date()
    folders = [
        p for p in queue_dir.iterdir()
        if p.is_dir() and p.name != "publicados" and (post_date(p) or today) <= today
        and not (p / "guardado.txt").exists()  # guardado = fora da fila até o Lucio liberar
    ]
    if not folders:
        return None
    for_today = [p for p in folders if post_date(p) == today]
    return min(for_today or folders, key=sort_key)


def public_url(path):
    rel_path = urllib.parse.quote(path.relative_to(ROOT).as_posix())
    base = env("MEDIA_BASE_URL")
    if not base:
        repo = env("GITHUB_REPOSITORY")
        if not repo:
            sys.exit("Erro: defina MEDIA_BASE_URL para rodar fora do GitHub Actions.")
        # o commit exato evita cache de versões antigas no raw.githubusercontent.com
        base = f"https://raw.githubusercontent.com/{repo}/{env('GITHUB_SHA', 'main')}"
    return f"{base.rstrip('/')}/{rel_path}"


class Instagram:
    def __init__(self):
        host = env("IG_API_HOST", "graph.instagram.com")
        self.version = env("IG_API_VERSION", "v23.0")
        self.user_id = env("IG_USER_ID", "me")
        self.token = env("IG_ACCESS_TOKEN", required=True)
        self.api = f"https://{host}/{self.version}"

    def create_container(self, **params):
        return request(f"{self.api}/{self.user_id}/media", dict(params, access_token=self.token))

    def wait_ready(self, container, attempts=60, interval=10):
        for _ in range(attempts):
            status = request(
                f"{self.api}/{container}?fields=status_code"
                f"&access_token={urllib.parse.quote(self.token)}"
            ).get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                sys.exit(f"Erro: o Instagram não conseguiu processar a mídia (status {status}).")
            time.sleep(interval)
        sys.exit("Erro: tempo esgotado esperando o Instagram processar a mídia.")

    def publish(self, container):
        return request(
            f"{self.api}/{self.user_id}/media_publish",
            {"creation_id": container, "access_token": self.token},
        )["id"]

    def post_carousel(self, images, caption):
        if len(images) == 1:
            container = self.create_container(image_url=public_url(images[0]), caption=caption)["id"]
        else:
            children = []
            for i, image in enumerate(images, 1):
                children.append(
                    self.create_container(image_url=public_url(image), is_carousel_item="true")["id"]
                )
                print(f"  slide {i}/{len(images)} enviado")
            for child in children:
                self.wait_ready(child, interval=3)
            container = self.create_container(
                media_type="CAROUSEL", children=",".join(children), caption=caption
            )["id"]
        self.wait_ready(container, interval=3)
        return self.publish(container)

    def post_reel(self, video, caption, trial=False):
        params = dict(media_type="REELS", video_url=public_url(video), caption=caption, share_to_feed="true")
        cover = video.parent / COVER_FILE
        if cover.exists():
            params["cover_url"] = public_url(cover)
        tags = video.parent / "marcar.txt"  # um @perfil por linha (opcional)
        if tags.exists():
            users = [u.strip().lstrip("@") for u in tags.read_text(encoding="utf-8").splitlines() if u.strip()]
            if users:
                params["user_tags"] = json.dumps([{"username": u} for u in users])
                print(f"  marcando: {', '.join(users)}")
        container = None
        if trial:
            try:
                trial_params = json.dumps({"graduation_strategy": "SS_PERFORMANCE"})
                container = self.create_container(**params, trial_params=trial_params)["id"]
                print("  publicando como Reel de teste (só não seguidores).")
            except SystemExit as e:
                # se a API não aceitar o teste, publica normal para não perder o horário
                print(f"  Reel de teste recusado, publicando normal:\n{e}")
        if container is None:
            try:
                container = self.create_container(**params)["id"]
            except SystemExit as e:
                if "user_tags" not in params:
                    raise
                # marcação recusada: publica sem marcar para não perder o horário
                print(f"  marcação recusada, publicando sem marcar:\n{e}")
                params.pop("user_tags")
                container = self.create_container(**params)["id"]
        print("  vídeo enviado, aguardando processamento...")
        self.wait_ready(container)
        return self.publish(container)


def archive(queue_dir, folder, media_id, slot=None, trial=False):
    published = queue_dir / "publicados"
    published.mkdir(exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    record = f"publicado_em: {now}\nmedia_id: {media_id}\n"
    if slot:
        record += f"horario: {slot}\n"
    if trial:
        record += "teste: sim\n"
    (published / f"{folder.name}.txt").write_text(record, encoding="utf-8")
    shutil.rmtree(folder)


def due_slot():
    """Devolve (fila, horário) do primeiro horário vencido de hoje sem post, ou None."""
    now = datetime.now(TIMEZONE)
    filled = set()
    for record in POSTS_DIR.glob("*/publicados/*.txt"):
        for line in record.read_text(encoding="utf-8").splitlines():
            if line.startswith("horario: "):
                filled.add(line[len("horario: "):].strip())
    for hhmm, queue in AGENDA:
        if now.date() < HORARIOS_A_PARTIR_DE.get(hhmm, now.date()):
            continue
        if now.date() > HORARIOS_ATE.get(hhmm, now.date()):
            continue
        if hhmm == "18:30" and (queue == "carrosseis" or now.date() >= SO_DO_DIA_A_PARTIR_DE):
            # só o post marcado para hoje; atrasado não toma o lugar do reel
            folder = next_post(POSTS_DIR / queue)
            if folder is None or post_date(folder) != now.date():
                continue
        hour, minute = map(int, hhmm.split(":"))
        when = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        slot = when.strftime("%Y-%m-%d %H:%M")
        if when <= now < when + timedelta(hours=JANELA_HORAS) and slot not in filled:
            if next_post(POSTS_DIR / queue) is not None:
                return queue, slot
    return None


def publish_next(queue, slot=None):
    """Publica o próximo post da fila. Devolve True se publicou."""
    queue_dir = POSTS_DIR / queue
    folder = next_post(queue_dir)
    if folder is None:
        print(f"Fila '{queue}' vazia. Nada a publicar.")
        return False

    caption_path = folder / CAPTION_FILE
    caption = caption_path.read_text(encoding="utf-8").strip() if caption_path.exists() else ""

    if queue == "reels":
        media = folder / VIDEO_FILE
        if not media.exists():
            sys.exit(f"Erro: {folder.name} não tem {VIDEO_FILE}.")
        print(f"Próximo reel: {folder.name}")
    else:
        media = images_in(folder)
        if not media:
            sys.exit(f"Erro: {folder.name} não tem imagens .jpg.")
        if len(media) > MAX_CAROUSEL:
            sys.exit(f"Erro: o carrossel tem {len(media)} imagens; o limite da API é {MAX_CAROUSEL}.")
        print(f"Próximo carrossel: {folder.name} ({len(media)} imagens)")
    print(f"Legenda:\n{caption or '(sem legenda)'}\n")

    ig = Instagram()

    if env("DRY_RUN") == "1":
        account = request(
            f"{ig.api}/{ig.user_id}?fields=username"
            f"&access_token={urllib.parse.quote(ig.token)}"
        )
        print(f"Conexão OK com a conta @{account.get('username')}.")
        print("DRY_RUN=1: nada foi publicado.")
        return False

    trial = queue == "reels" and slot is not None and slot[11:] in TESTE_HORARIOS
    media_id = ig.post_reel(media, caption, trial) if queue == "reels" else ig.post_carousel(media, caption)
    print(f"Publicado com sucesso! ID da mídia: {media_id}")
    archive(queue_dir, folder, media_id, slot, trial)
    return True


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in QUEUES + ("auto",):
        sys.exit(f"Uso: python {Path(__file__).name} auto|{'|'.join(QUEUES)}")
    if sys.argv[1] != "auto":
        publish_next(sys.argv[1])
        return
    # publica todos os horários vencidos (ex.: o das 9h atrasou e já deu 12h)
    published = 0
    for _ in range(len(AGENDA)):
        due = due_slot()
        if due is None:
            break
        queue, slot = due
        print(f"Horário {slot} ({queue}) vencido e ainda sem post.")
        if not publish_next(queue, slot):
            break
        published += 1
        print()
    if published == 0:
        print("Nenhum horário vencido com post na fila. Nada a publicar.")


if __name__ == "__main__":
    main()
