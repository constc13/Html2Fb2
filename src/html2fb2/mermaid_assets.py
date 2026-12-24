"""Registry of pre-rendered Mermaid diagrams bundled with the package.

Keys are SHA-256 hex digests of the normalized Mermaid source (CRLF/CR -> LF,
trimmed). Values pair the PNG file name in ``assets/mermaid`` with the image
alt text.
"""

from __future__ import annotations

MERMAID_ASSETS: dict[str, tuple[str, str]] = {
    "e45d358dee496c930d90ef4a79e9a571b20646d3e7b49a7f6d945d67fea86863": (
        "e45d358dee496c930d90ef4a79e9a571b20646d3e7b49a7f6d945d67fea86863.png",
        'Схема 1. Карта маршрута обучения',
    ),
    "4e67b3e8ea233eb27b159dfa0837fae3a127831ef9d1abd4377a78eec8f9d1d0": (
        "4e67b3e8ea233eb27b159dfa0837fae3a127831ef9d1abd4377a78eec8f9d1d0.png",
        'Схема 5. Дерево атрибуции слоя отказа',
    ),
    "4aa15c18561f7af20fc26ec7bd0bd992da48d7676a5699bc9921f18fdb96dae0": (
        "4aa15c18561f7af20fc26ec7bd0bd992da48d7676a5699bc9921f18fdb96dae0.png",
        'Схема 3. Контур управления агентом',
    ),
    "58e8f1cc063129d05dea389c635b18791723b8cc0c1f69d3383ae81c97300919": (
        "58e8f1cc063129d05dea389c635b18791723b8cc0c1f69d3383ae81c97300919.png",
        'Схема 2. Пять подсистем harness и что между ними течёт',
    ),
    "4fbd5ce35fd52073ed97d1ed977f968f2b39824bbe89738d415d30211f22e0a2": (
        "4fbd5ce35fd52073ed97d1ed977f968f2b39824bbe89738d415d30211f22e0a2.png",
        'Схема 6. Жизненный цикл фичи',
    ),
    "92abeb1643b0217b24cf18ddfb8fa184fa6c2d40c8435f3e5415aeebf041b28c": (
        "92abeb1643b0217b24cf18ddfb8fa184fa6c2d40c8435f3e5415aeebf041b28c.png",
        'Схема 8. Жизненный цикл сессии',
    ),
    "c488ab9cd5ba4570c592bf3c71ac97638566f29c1bc8b659503146219e5639e3": (
        "c488ab9cd5ba4570c592bf3c71ac97638566f29c1bc8b659503146219e5639e3.png",
        'Схема 9. Анатомия автономного цикла',
    ),
    "4f6db75cf99371b5eba10dae2d7e961b904ff49c1b41fe7124904f160e6d7b7d": (
        "4f6db75cf99371b5eba10dae2d7e961b904ff49c1b41fe7124904f160e6d7b7d.png",
        'Схема 10. Граф процессов с анкерами',
    ),
    "1896e7bba20339b6f5770b1c804bc8c82988676bae356d5695582fa80a3afdf0": (
        "1896e7bba20339b6f5770b1c804bc8c82988676bae356d5695582fa80a3afdf0.png",
        'Схема 13. Что где проверяется',
    ),
    "5428b21c7625e0afb140b2717220f0a107b87fb6e10d5fedb65a194e9855c73a": (
        "5428b21c7625e0afb140b2717220f0a107b87fb6e10d5fedb65a194e9855c73a.png",
        'Схема 11. Карта артефактов репозитория',
    ),
    "bada6602ac6188c033b6126f0ab99c5639c304f4771ff1b9d27a73cd9364c4d6": (
        "bada6602ac6188c033b6126f0ab99c5639c304f4771ff1b9d27a73cd9364c4d6.png",
        'Схема 12. Что добавить в harness следующим',
    ),
    "a079f24c382f764f51c5afbabfe5b44913f6d7a38452b18b4b948efe6de9d0be": (
        "a079f24c382f764f51c5afbabfe5b44913f6d7a38452b18b4b948efe6de9d0be.png",
        'Схема 14. Дерево развития harness-инженера',
    ),
}
