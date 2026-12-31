"""
donchian-intradia-30m-v1 y donchian-intradia-1h-v1: la misma regla de la v2/v3, con HORIZONTE MAS CORTO.

PEDIDO (2026-12-31): "hazlo que empiece a operar en velas mas pequenas, para tener mas datos para entrenar a
nuestros traders". Temporalidades elegidas por el usuario: 30m y 1h.

QUE SIGNIFICA "VELAS MAS CHICAS" ACA. Hay dos perillas distintas y solo una da mas operaciones:

  (a) misma ventana de tiempo, vela mas fina -> se multiplican los canales por la razon de temporalidades
      (20 velas de 4h = 160 velas de 30m). Mejora la precision de la entrada y del stop, pero la cantidad de
      operaciones queda IGUAL, porque el canal sigue midiendo los mismos dias.
  (b) mismo canal CONTADO EN VELAS, ventana de tiempo mas corta -> muchas mas senales.

Esto es (b): CHANNELS, VOL_WINDOW, TARGET_VOL y MAX_LEVERAGE se heredan sin tocar, y lo que se encoge es el
tiempo que representan. El canal largo (160 velas) pasa de 26,7 dias en 4h a 6,7 dias en 1h y 3,3 dias en 30m.
Por eso NO es "la v3 con otro timeframe": es una estrategia distinta, se pre-registra con nombre propio y se
mide en el laboratorio antes de creerle nada (CLAUDE.md, "Anti-p-hacking").

LO QUE HABIA QUE ARREGLAR PARA QUE FUNCIONE. Cambiar `timeframe` a secas rompia la estrategia en silencio:
`BARS_PER_YEAR = 6 * 365` es un literal de 4h. Con el valor de 4h corriendo en 30m, la volatilidad anualizada
sale subestimada por sqrt(8) = 2,83, con lo cual `scale = TARGET_VOL / vol` queda siempre por encima de
MAX_LEVERAGE y se clava en el tope: el dimensionado por volatilidad deja de dimensionar y todas las entradas
pasan a ser de tamano completo. Aca se calcula con `barras_por_ano(self.timeframe)`, igual que el laboratorio.

LA BANDA DEL STOP TAMBIEN BAJA. Medida el 2026-12-30 sobre 439 dias, 7 simbolos y 4,4 M de velas de 1m, la
distancia cruda 3*ATR(14)/precio vale:

    vela    p10       p50       p90      p50 vs costo de ida y vuelta (0,14 %)
    30m     0,925 %   1,742 %   2,938 %  12,4x
    1h      1,433 %   2,535 %   4,100 %  18,1x
    4h      3,603 %   5,254 %   8,355 %  37,5x

Usar la banda de 4h en 30m seria repetir el error que la v3 vino a corregir, al reves: un piso de 3,6 % cuando
el movimiento tipico de la vela es 1,74 % deja un objetivo a +7,2 % que no se alcanza nunca.

NO SE TOCA NADA MAS: senales de la v1, relacion 1:2, el f congelado en el `enter_tag`, el stop y el objetivo
como ordenes en Bybit (`POST /v5/position/trading-stop`) con su revalidacion, y la salida SOLO por stop u
objetivo. El rango de sanidad del tag (TAG_MIN/TAG_MAX) cubre estas bandas sin cambios, asi que convivir con
operaciones de la v3 en la misma base no deja ninguna huerfana.
"""

from __future__ import annotations

import pandas as pd
from DonchianEnsembleV1 import barras_por_ano, donchian_target
from DonchianEnsembleV2 import DonchianEnsembleV2

# Copia literal de BANDA_MEDIDA de heatsignal/lab/sltp.py (el venv de Freqtrade no tiene heatsignal).
# Un test compara los dos lados y falla si se separan.
SL_MIN_30M = 0.00925   # p10 medido en 30m
SL_MAX_30M = 0.02938   # p90 medido en 30m
SL_MIN_1H = 0.01433    # p10 medido en 1h
SL_MAX_1H = 0.04100    # p90 medido en 1h


class DonchianIntradiaV1(DonchianEnsembleV2):
    """Base sin temporalidad propia: no se opera directamente, se opera una de las dos de abajo.

    Lo unico que agrega sobre la v2 es corregir las barras por ano segun la temporalidad efectiva. Se lee
    `self.timeframe` y no una constante porque Freqtrade deja que el config pise la temporalidad de la clase:
    si el config dijera otra cosa, este es el valor que de verdad rige las velas que llegan.
    """

    INTERFACE_VERSION = 3

    def _target(self, dataframe: pd.DataFrame) -> pd.Series:
        return donchian_target(dataframe, bars_per_year=barras_por_ano(self.timeframe))


class Donchian30mV1(DonchianIntradiaV1):
    """donchian-intradia-30m-v1. Canal corto 10 h, canal largo 3,3 dias, volatilidad sobre 3,75 dias."""

    timeframe = "30m"
    SL_LO = SL_MIN_30M
    SL_HI = SL_MAX_30M
    # Piso de seguridad: el f mas ancho que ESTA version puede poner. Literal y no -SL_MAX_30M porque el panel
    # lo lee con ast.literal_eval, que no entiende una operacion unaria; un test ata los dos valores.
    # custom_stoploss lo aprieta al f real de cada operacion, asi que esto solo actua si todo lo demas falla.
    stoploss = -0.02938


class Donchian1hV1(DonchianIntradiaV1):
    """donchian-intradia-1h-v1. Canal corto 20 h, canal largo 6,7 dias, volatilidad sobre 7,5 dias."""

    timeframe = "1h"
    SL_LO = SL_MIN_1H
    SL_HI = SL_MAX_1H
    stoploss = -0.04100
