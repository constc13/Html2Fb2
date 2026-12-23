# Harness Engineering

Вводный абзац с **жирным**, *курсивом*, ~~зачёркнутым~~ и `inline_code()`.
Вторая строка абзаца с [якорем](#section-two), [гайдом](docs/guide.md) и
[внешней ссылкой](https://example.org/external).

## Section Two

- Первый пункт
  - Вложенный пункт A
  - Вложенный пункт B
- Второй пункт со [ссылкой на код](app.py)

1. Первый шаг
2. Второй шаг

> Цитата с **выделением**.

| Шаг | Время | Комментарий |
| --- | :---: | ---: |
| Сборка | 5 мин | `make build` |
| Тест | 2 мин | **зелёный** |

```python
def deploy():
    return "ok"
```

```mermaid
graph TD
  A --> B
```

---

![Схема](docs/diagram.png)

![Внешняя](https://cdn.example.com/cdn.png)

[За пределы](../escape.md)
