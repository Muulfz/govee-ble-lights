"""Sessao BLE Govee com a encriptacao da app Govee Home 7.7.02.

Reconstruida por REA a 2026-10-12 (relatorio C:\\android-tools\\re\\reports\\govee-ble-rea.md) e validada ao vivo
a 2026-10-13 no H66A1 do quarto (V2, AES-GCM) e no H6604 da sala (V1, AES-ECB + RC4).
V0 = aparelho sem encriptacao (modelos antigos): tramas em claro, como a integracao original.
As tres chaves sao constantes da app (iguais para todos os aparelhos) e vivem em keys.json, nunca no log.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

_U = "00010203-0405-0607-0809-0a0b0c0d{}"
NOTIFY, WRITE, INFO = _U.format("2b10"), _U.format("2b11"), _U.format("2b12")
# Lido no import (o HA importa integracoes custom fora do event loop)
KEYS = {k: bytes.fromhex(v) for k, v in json.loads((Path(__file__).parent / "keys.json").read_text()).items()}


class GoveeError(Exception):
    """Falha de handshake ou de resposta do aparelho."""


def frame(head: int, cmd: int, payload=b"") -> bytes:
    """Trama de 20 bytes: head, cmd, payload com zeros, XOR dos 19 primeiros."""
    b = (bytes([head, cmd]) + bytes(payload)).ljust(19, b"\0")
    x = 0
    for v in b:
        x ^= v
    return b + bytes([x])


def _rc4(data: bytes, key: bytes) -> bytes:
    s, j = list(range(256)), 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 255
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for c in data:
        i = (i + 1) & 255
        j = (j + s[i]) & 255
        s[i], s[j] = s[j], s[i]
        out.append(s[(s[i] + s[j]) & 255] ^ c)
    return bytes(out)


def _safe(data: bytes, key: bytes, enc: bool = True) -> bytes:
    """Safe.d / Safe.b: AES-128-ECB nos blocos de 16 bytes e RC4 no resto."""
    c = Cipher(algorithms.AES(key), modes.ECB())
    op = c.encryptor() if enc else c.decryptor()
    n = len(data) // 16 * 16
    return op.update(data[:n]) + op.finalize() + _rc4(data[n:], key)


def _gcm_enc(key: bytes, nonce: bytes, pt: bytes, aad: bytes) -> bytes:
    e = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    e.authenticate_additional_data(aad)
    return e.update(pt) + e.finalize() + e.tag[:12]  # tag de 96 bits, como a app


def _gcm_dec(key: bytes, nonce: bytes, ct_tag: bytes, aad: bytes) -> bytes:
    d = Cipher(algorithms.AES(key), modes.GCM(nonce, ct_tag[-12:], min_tag_length=12)).decryptor()
    d.authenticate_additional_data(aad)
    return d.update(ct_tag[:-12]) + d.finalize()


def _split(data: bytes, count_at: int, size: int = 20) -> list[bytes]:
    """BytesUtils.e: partes de 20; o n.o de partes vai para data[count_at]; seguintes = [i+1 | FF] + parte."""
    data = bytearray(data)
    n = -(-len(data) // size)
    data[count_at] = n
    out = []
    for i in range(n):
        part = bytes(data[i * size:(i + 1) * size])
        out.append(part if i == 0 else bytes([0xFF if i == n - 1 else i + 1]) + part)
    return out


class GoveeSession:
    """Uma ligacao: liga, faz handshake, troca tramas, desliga (async with)."""

    def __init__(self, ble_device, adv_encrypted: bool) -> None:
        self._dev, self._adv_encrypted = ble_device, adv_encrypted
        self.client = None
        self._q: asyncio.Queue[bytes] = asyncio.Queue()
        self._join = b""
        self._ultima = b""
        self.version = 0
        self._big = True

    async def __aenter__(self) -> GoveeSession:
        try:
            self.client = await establish_connection(BleakClientWithServiceCache, self._dev, self._dev.address)
            if not self.client.services.get_characteristic(WRITE):
                # Cache de servicos velha (H6604 a 2026-10-13: "2b11 was not found"): limpar e descobrir de novo
                await self.client.clear_cache()
                await self._disconnect()
                self.client = await establish_connection(BleakClientWithServiceCache, self._dev, self._dev.address)
            await self._start()
        except BaseException:
            await self._disconnect(preserve_error=True)
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        await self._disconnect(preserve_error=exc[0] is not None)

    async def _disconnect(self, *, preserve_error: bool = False) -> None:
        """Fecha a ligação, mesmo durante cancelamento, sem esconder a falha original."""
        client, self.client = self.client, None
        if client is None:
            return
        # Skip BlueZ disconnect if already disconnected (avoids DoesNotExist/UnknownObject noise).
        if not getattr(client, "is_connected", True):
            return
        # A sessão pode expirar precisamente durante o fecho. A tarefa de
        # limpeza tem o seu próprio limite e não morre com a ordem cancelada.
        close = asyncio.create_task(asyncio.wait_for(client.disconnect(), timeout=3))
        try:
            await asyncio.shield(close)
        except asyncio.CancelledError:
            await asyncio.gather(close, return_exceptions=True)
            raise
        except Exception as err:
            if not preserve_error:
                raise GoveeError("Falhou a desconexão BLE") from err
            _LOGGER.warning("Govee: falhou a desconexão BLE: %s", err)

    def _on_notify(self, _char, data: bytearray) -> None:
        data = bytes(data)
        # O BlueZ pode entregar cada notificacao varias vezes seguidas (9 no H6604 a 2026-12-26): a copia do passo 1
        # era tomada pela resposta ao passo 2 e a luz ficava indisponivel ate reiniciar o servidor.
        if data == self._ultima:
            return
        self._ultima = data
        if self.version != 2 or self._big:
            self._q.put_nowait(data)
        elif data[0] == 0xE7 and data[1] in (0x19, 0x1A):  # MTU pequeno: juntar partes
            self._join = data
        elif self._join:
            self._join += data[1:]
            if data[0] == 0xFF:
                self._q.put_nowait(self._join)
                self._join = b""

    async def _start(self) -> None:
        for uuid in (NOTIFY, WRITE):
            ch = self.client.services.get_characteristic(uuid)
            if ch and "notify" in ch.properties:
                await self.client.start_notify(ch, self._on_notify)
        info = None
        if self.client.services.get_characteristic(INFO):
            info = bytes(await self.client.read_gatt_char(INFO))
        declared = info[1] if info and info[0] in (1, 2) else 0
        self.version = 2 if declared == 2 else 1 if (declared == 1 or self._adv_encrypted) else 0
        self._big = self.client.mtu_size > 47
        if self.version == 1:
            await self._handshake_v1()
        elif self.version == 2:
            await self._handshake_v2()

    async def _write(self, data: bytes) -> None:
        await self.client.write_gatt_char(WRITE, data, response=False)

    async def _espera(self, ler, cabeca: bytes, timeout: float = 6) -> bytes:
        """Primeira mensagem com este cabecalho; o resto deita-se fora."""
        async with asyncio.timeout(timeout):
            while True:
                r = ler(await self._q.get())
                if r.startswith(cabeca):
                    return r

    async def _handshake_v1(self) -> None:
        k = KEYS["comm"]
        await self._write(_safe(frame(0xE7, 0x01, os.urandom(17)), k))
        ler = lambda b: _safe(b, k, enc=False)
        self._session = (await self._espera(ler, b"\xe7\x01"))[2:18]
        await self._write(_safe(frame(0xE7, 0x02, os.urandom(17)), k))
        await self._espera(ler, b"\xe7\x02")

    async def _handshake_v2(self) -> None:
        self._civ, nonce = os.urandom(8), os.urandom(12)
        if self._big:
            head = bytes([0xE7, 0x11, 0x01]) + nonce + b"\x0c"
            await self._write(head + _gcm_enc(KEYS["x"], nonce, self._civ, head))
            r = await self._espera(bytes, b"\xe7\x11")
            if r[2]:
                raise GoveeError(f"handshake V2 recusado ({r[:3].hex()})")
            plain = _gcm_dec(KEYS["x"], r[3:15], r[15:], r[:15])
        else:
            head = bytes([0xE7, 0x19, 0x01, 0x02]) + nonce + b"\x0c"
            for part in _split(head + _gcm_enc(KEYS["x"], nonce, self._civ, head), 3):
                await self._write(part)
            r = await self._espera(bytes, b"\xe7\x19")
            if r[2]:
                raise GoveeError(f"handshake V2 recusado ({r[:3].hex()})")
            plain = _gcm_dec(KEYS["x"], r[4:16], r[16:], r[:16])
        self._div, self._ctr = plain[:8], 1
        e = Cipher(algorithms.AES(KEYS["y"]), modes.ECB()).encryptor()
        self._dkey = e.update(plain[8:19].ljust(16, b"\0")) + e.finalize()

    async def send(self, f: bytes) -> None:
        """Envia uma trama de 20 bytes (cifrada conforme a versao)."""
        if self.version == 0:
            await self._write(f)
        elif self.version == 1:
            await self._write(_safe(f, self._session))
        else:
            ctr = self._ctr.to_bytes(4, "big")
            self._ctr += 1
            if self._big:
                await self._write(ctr + _gcm_enc(self._dkey, self._civ + ctr, f, ctr))
            else:
                aad = b"\xe7\x1a\x02" + ctr
                for part in _split(aad + _gcm_enc(self._dkey, self._civ + ctr, f, aad), 2):
                    await self._write(part)

    def _abrir(self, r: bytes) -> bytes:
        if self.version == 0:
            return r
        if self.version == 1:
            return _safe(r, self._session, enc=False)
        if self._big:
            return _gcm_dec(self._dkey, self._div + r[:4], r[4:], r[:4])
        return _gcm_dec(self._dkey, self._div + r[3:7], r[7:], r[:7])

    async def request(self, f: bytes, n: int = 2, timeout: float = 4.0) -> bytes:
        """Envia e devolve a resposta com o mesmo cabecalho (33 xx = ack, AA xx = leitura)."""
        if self.version != 2:  # sem contador, dois pedidos iguais tem respostas iguais: a segunda nao e copia
            self._ultima = b""
        await self.send(f)
        try:
            r = await self._espera(self._abrir, f[:n], timeout=timeout)
        except TimeoutError as err:
            raise GoveeError(f"sem resposta a {f[:2].hex()}") from err
        if f[0] == 0x33 and r[2] != 0:
            # a app trata [2]==0 como OK; por confirmar em todos os comandos antes de virar erro
            _LOGGER.warning("Govee: possivel nack a %s -> %s", f[:3].hex(), r[:6].hex())
        return r
