# PugTUI

![A black pug wearing a diamond-studded gold grill](assets/luna.png)

A keyboard-first terminal workspace for dbt and PostgreSQL. Build a model, trace a failed test to the rows that caused it, and check the fix. Also supports Cloudflare D1 and local Parquet.

Install with [uv](https://docs.astral.sh/uv/), then open your dbt project:

```sh
uv tool install --python 3.13 git+https://github.com/harryvgiunta/pugtui.git
pugtui .
```

For a SQL session without dbt, run `pugtui`. Use a development target or restricted database role.

[User guide](GUIDE.md) · [Migrate from PGTUI](GUIDE.md#import-connections-from-pgtui) · [Watch an investigation](assets/investigate-order-grain.gif) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)
