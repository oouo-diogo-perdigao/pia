"""True/False não podem ser lidos como timestamp Unix em converter_data."""

import unittest
from datetime import datetime, timezone

from podcast_automation.main import converter_data, data_criacao

SENTINELA = datetime.max.replace(tzinfo=timezone.utc)
EPOCH_0 = datetime.fromtimestamp(0, tz=timezone.utc)
EPOCH_1 = datetime.fromtimestamp(1, tz=timezone.utc)


class ConverterDataTests(unittest.TestCase):
    def test_booleanos_nao_sao_timestamp_unix(self):
        for valor in (True, False):
            with self.subTest(valor=valor):
                with self.assertRaises((TypeError, ValueError)):
                    converter_data(valor)

    def test_inteiros_e_float_validos_incluindo_zero_e_um(self):
        self.assertEqual(converter_data(0), EPOCH_0)
        self.assertEqual(converter_data(1), EPOCH_1)
        self.assertEqual(
            converter_data(1.5),
            datetime.fromtimestamp(1.5, tz=timezone.utc),
        )

    def test_texto_iso_e_valor_vazio(self):
        self.assertEqual(
            converter_data("2024-01-02T03:04:05Z"),
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(converter_data(""), SENTINELA)
        self.assertEqual(converter_data(None), SENTINELA)

    def test_data_criacao_rejeita_created_time_booleano(self):
        with self.assertRaises((TypeError, ValueError)):
            data_criacao({"createdTime": True})
        self.assertEqual(
            data_criacao(
                {"createdTime": False, "modifiedTime": "2024-01-02T03:04:05Z"}
            ),
            datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
