{#
    今回のバッチ（1回の dbt run でRaw Vault に流す範囲）を絞り込む WHERE 条件を返す。

    使い方（前段モデル）:
        select * from {{ ref('...')}}
        where {{ current_batch_filter() }}
    
    実行時は変数 load_date (YYYY-MM-DD) が必須:
        dbt run --vars '{load_date: 2026-10-30}'
    
    B 案（未処理分の自動判定）に移行するときは、このマクロの中身だけを差し替える。
#}
{% macro current_batch_filter(column_name='_file_date') -%}

    {#- パース時 (execute = false) は変数を検査しない。dbt parse / dbt ls を変数なしで通すため -#}
    {%- if not execute -%}
        {{- return('1 = 1') -}}
    {%- endif -%}

    {%- set raw_value = var('load_date', none) -%}

    {%- if raw_value is none or (raw_value | string) == '' -%}
        {{- exceptions.raise_compiler_error(
            '変数 load_date が未指定です（例: dbt run --vars {load_date: 2026-10-30}）'
        ) -}}
    {%- endif -%}

    {#- YAML は引用符なしの 2026-10-30 を日付型として読むため。文字列にそろえる -#}
    {%- set load_date = raw_value | string -%}

    {%- if not modules.re.match('^[0-9]{4}-[0-9]{2}-[0-9]{2}$', load_date) -%}
        {{- exceptions.raise_compiler_error(
            'load_date は YYYY-MM-DD 形式で指定してください（指定値: ' ~ load_date ~ '）'
        ) -}}
    {%- endif -%}

    {{- log('current_batch_filter: ' ~ column_name ~ ' = ' ~ load_date, info=true) -}}

    {{- column_name }} = cast('{{ load_date }}' as date)

{%- endmacro %}
