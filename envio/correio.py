"""Envio de relatório por e-mail (SMTP padrão do Python, sem dependência extra).

Configuração por variáveis de ambiente (funciona com Gmail, Outlook, Zoho, servidor da faculdade...):
    SIMPA_SMTP_HOST       servidor SMTP (ex.: smtp.gmail.com). Sem ele, o envio fica desativado.
    SIMPA_SMTP_PORT       padrão 587
    SIMPA_SMTP_SEGURANCA  starttls (padrão, porta 587) | ssl (porta 465) | nenhuma
    SIMPA_SMTP_USER       usuário de login no servidor (geralmente o próprio e-mail)
    SIMPA_SMTP_SENHA      senha. No Gmail use uma "senha de app" (conta com verificação em 2 etapas).
    SIMPA_SMTP_REMETENTE  endereço do "De" (padrão: o SIMPA_SMTP_USER)

Modo de teste, sem servidor nenhum:
    SIMPA_EMAIL_MODO=arquivo   grava o e-mail como .eml na pasta emails_enviados/ em vez de enviar.
"""
import os
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from html import escape
from pathlib import Path

PASTA_TESTE = Path(__file__).resolve().parent.parent / "emails_enviados"
_EMAIL_RE = re.compile(r"^[^@\s<>\",;]{1,64}@[^@\s<>\",;]{1,255}\.[^@\s<>\",;]{2,}$")


class EnvioIndisponivel(Exception):
    """E-mail não configurado ou servidor recusou. A mensagem é segura para mostrar ao usuário."""


def email_valido(valor):
    return bool(valor) and len(valor) <= 254 and bool(_EMAIL_RE.match(valor))


def configurado():
    return os.environ.get("SIMPA_EMAIL_MODO") == "arquivo" or bool(os.environ.get("SIMPA_SMTP_HOST"))


def _linha(texto):
    """Cabeçalho de e-mail não pode ter quebra de linha (injeção de cabeçalho)."""
    return re.sub(r"\s+", " ", str(texto)).strip()


def _html(titulo, subtitulo, texto, rodape):
    paragrafos = "".join(
        f'<p style="margin:0 0 14px;line-height:1.65">{escape(p).replace(chr(10), "<br>")}</p>'
        for p in re.split(r"\n\s*\n", texto.strip()) if p.strip())
    return f"""<!doctype html><html lang="pt-BR"><body style="margin:0;background:#f3f5f9;padding:24px 12px;font-family:Arial,Helvetica,sans-serif;color:#1b2333">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
<table role="presentation" width="620" cellpadding="0" cellspacing="0" style="max-width:620px;background:#ffffff;border:1px solid #dfe3ec;border-radius:8px;overflow:hidden">
<tr><td style="background:#14213d;color:#ffffff;padding:20px 28px"><div style="font-size:20px;font-weight:bold;letter-spacing:.5px">SIMPA</div>
<div style="font-size:12px;color:#b9c3e0;margin-top:2px">Sistema Inteligente de Monitoramento e Predição Acadêmica</div></td></tr>
<tr><td style="padding:26px 28px 8px"><div style="font-size:18px;font-weight:bold;margin-bottom:4px">{escape(titulo)}</div>
<div style="font-size:13px;color:#5b6478;margin-bottom:20px">{escape(subtitulo)}</div>{paragrafos}</td></tr>
<tr><td style="padding:14px 28px 22px;font-size:12px;color:#6b7488;border-top:1px solid #e6e9f1">{escape(rodape)}</td></tr>
</table></td></tr></table></body></html>"""


def montar_mensagem(destino, titulo, subtitulo, texto, remetente, revisado_por=None):
    origem = ("Relatório gerado por IA a partir dos dados do SIMPA e editado por " + _linha(revisado_por) + "; "
              if revisado_por else "Relatório gerado por IA a partir dos dados do SIMPA; ")
    rodape = (origem + "pode conter imprecisões e as causas são hipóteses a confirmar. Contém dados pessoais "
              "de alunos (LGPD): não encaminhe nem armazene fora dos canais da instituição.")
    msg = EmailMessage()
    msg["Subject"] = _linha(titulo)[:200]
    msg["From"] = remetente
    msg["To"] = destino
    msg["Message-ID"] = make_msgid(domain="simpa.local")
    msg.set_content(f"{titulo}\n{subtitulo}\n\n{texto.strip()}\n\n--\n{rodape}\n")
    msg.add_alternative(_html(titulo, subtitulo, texto, rodape), subtype="html")
    return msg


def enviar_relatorio(destino, titulo, subtitulo, texto, revisado_por=None):
    """Envia (ou grava .eml no modo de teste). Levanta EnvioIndisponivel com mensagem amigável."""
    if not email_valido(destino):
        raise EnvioIndisponivel("Informe um e-mail válido.")
    if not configurado():
        raise EnvioIndisponivel("O envio de e-mail não está configurado no servidor "
                                "(defina SIMPA_SMTP_HOST, SIMPA_SMTP_USER e SIMPA_SMTP_SENHA).")

    usuario = os.environ.get("SIMPA_SMTP_USER", "")
    remetente = os.environ.get("SIMPA_SMTP_REMETENTE") or usuario or "simpa@localhost"
    msg = montar_mensagem(destino, titulo, subtitulo, texto, formataddr(("SIMPA", remetente)), revisado_por)

    if os.environ.get("SIMPA_EMAIL_MODO") == "arquivo":
        PASTA_TESTE.mkdir(exist_ok=True)
        nome = datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".eml"
        (PASTA_TESTE / nome).write_bytes(bytes(msg))
        return

    host = os.environ["SIMPA_SMTP_HOST"]
    porta = int(os.environ.get("SIMPA_SMTP_PORT", "587"))
    seguranca = os.environ.get("SIMPA_SMTP_SEGURANCA", "starttls").lower()
    contexto = ssl.create_default_context()
    try:
        if seguranca == "ssl":
            servidor = smtplib.SMTP_SSL(host, porta, timeout=20, context=contexto)
        else:
            servidor = smtplib.SMTP(host, porta, timeout=20)
        with servidor:
            if seguranca == "starttls":
                servidor.starttls(context=contexto)
            if usuario:
                servidor.login(usuario, os.environ.get("SIMPA_SMTP_SENHA", ""))
            servidor.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise EnvioIndisponivel("O servidor de e-mail recusou o login. Confira SIMPA_SMTP_USER e SIMPA_SMTP_SENHA.")
    except (smtplib.SMTPException, OSError):
        raise EnvioIndisponivel("Não consegui enviar o e-mail agora. Confira o servidor SMTP e tente de novo.")
