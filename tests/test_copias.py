"""O BlueZ entrega cada resposta varias vezes: a conversa tem de ignorar as copias (H6604, 2026-12-26).

Correr com `py -P test_copias.py`: sem o -P, o select.py desta pasta tapa o do Python.
"""

import asyncio
import os
import sys
import types
import unittest

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from test_govee_session_cleanup import _load_crypto


class _Aparelho:
    """H6604 (V1) ou H66A1 (V2, MTU grande) a fingir, com cada notificacao repetida."""

    def __init__(self, versao, copias, mtu=100):
        self.versao, self.copias, self.crypto, self.pedidos = versao, copias, None, []
        self.mtu_size, self.ctr, self.junta = mtu, 0, b""
        self.services = types.SimpleNamespace(get_characteristic=lambda uuid: types.SimpleNamespace(properties=["notify"], uuid=uuid))

    async def start_notify(self, _char, callback):
        self.callback = callback

    async def read_gatt_char(self, _char):
        return bytes([1, self.versao])

    async def disconnect(self):
        pass

    def _responde(self, dados):
        # Cada parte chega varias vezes seguidas, espalhada no tempo como no BlueZ.
        partes = [dados] if self.versao == 1 or self.mtu_size > 47 else self.crypto._split(dados, 3 if dados[1] == 0x19 else 2)
        for i, parte in enumerate(p for p in partes for _ in range(self.copias)):
            asyncio.get_running_loop().call_later(i * 0.0005, self.callback, None, bytearray(parte))

    async def write_gatt_char(self, _char, dados, response=False):
        c = self.crypto
        if self.versao == 1:
            comum = c._safe(dados, c.KEYS["comm"], enc=False)
            if comum[:2] == b"\xe7\x01":
                self.sessao = os.urandom(16)
                return self._responde(c._safe(c.frame(0xE7, 0x01, self.sessao), c.KEYS["comm"]))
            if comum[:2] == b"\xe7\x02":
                return self._responde(c._safe(c.frame(0xE7, 0x02), c.KEYS["comm"]))
            pedido = c._safe(dados, self.sessao, enc=False)
            return self._responde(c._safe(self._valor(pedido), self.sessao))
        if self.mtu_size <= 47:
            self.junta = dados if dados[:1] == b"\xe7" and dados[1] in (0x19, 0x1A) else self.junta + dados[1:]
            if dados[0] != 0xFF:
                return
            dados = self.junta
            if dados[1] == 0x1A:
                dados = dados[3:]
        if dados[:2] in (b"\xe7\x11", b"\xe7\x19"):
            n = 15 if dados[1] == 0x11 else 16
            self.civ = c._gcm_dec(c.KEYS["x"], dados[n - 12:n], dados[n + 1:], dados[:n + 1])
            self.div, parte, nonce = os.urandom(8), os.urandom(11), os.urandom(12)
            e = c.Cipher(c.algorithms.AES(c.KEYS["y"]), c.modes.ECB()).encryptor()
            self.chave = e.update(parte.ljust(16, b"\0")) + e.finalize()
            cabeca = (b"\xe7\x11\x00" if n == 15 else b"\xe7\x19\x00\x03") + nonce
            return self._responde(cabeca + c._gcm_enc(c.KEYS["x"], nonce, self.div + parte, cabeca))
        antes = b"" if self.mtu_size > 47 else b"\xe7\x1a\x02"
        pedido = c._gcm_dec(self.chave, self.civ + dados[:4], dados[4:], antes + dados[:4])
        self.ctr += 1
        ctr = self.ctr.to_bytes(4, "big")
        self._responde(antes + ctr + c._gcm_enc(self.chave, self.div + ctr, self._valor(pedido), antes + ctr))

    def _valor(self, pedido):
        self.pedidos.append(pedido[:3])
        return self.crypto.frame(pedido[0], pedido[1], bytes([pedido[2] if pedido[1] == 0xA5 else len(self.pedidos)]))


class CopiasTest(unittest.IsolatedAsyncioTestCase):
    async def test_le_certo_com_uma_ou_nove_copias(self):
        for versao, mtu in ((1, 100), (2, 100), (2, 23)):
            for copias in (1, 9):
                with self.subTest(versao=versao, mtu=mtu, copias=copias):
                    ap = _Aparelho(versao, copias, mtu)
                    ap.crypto = crypto = _load_crypto([ap])
                    async with crypto.GoveeSession(types.SimpleNamespace(address="x"), True) as s:
                        self.assertEqual(s.version, versao)
                        lidos = [(await s.request(crypto.frame(0xAA, cmd)))[2] for cmd in (0x01, 0x04, 0x05)]
                        # O mesmo pedido duas vezes seguidas nao pode ler a resposta velha.
                        lidos += [(await s.request(crypto.frame(0x33, 0x05)))[2] for _ in range(2)]
                        paginas = [(await s.request(crypto.frame(0xAA, 0xA5, [n]), 3))[2] for n in (1, 2, 3, 4)]
                    self.assertEqual(lidos, [1, 2, 3, 4, 5])
                    self.assertEqual(paginas, [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
