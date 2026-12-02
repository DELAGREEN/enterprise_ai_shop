/* Рендер формул в ответах модели.
 *
 * Модель отвечает LaTeX-подобным текстом: «$I_x$» (настоящая формула) и
 * «см$^4$» (просто степень, обёрнутая в доллары). marked про «$» ничего
 * не знает, поэтому формулы выводились как есть. Здесь мы доучиваем marked
 * двум конструкциям — строчной и блочной — и рендерим их через KaTeX.
 *
 * Три правила, без которых «$» в русском тексте — это цена, а не формула:
 *   1) доллар не может быть частью «$$»;
 *   2) сразу после открывающего и перед закрывающим «$» нет пробела
 *      (отсекает «от 5$ до 10$»);
 *   3) внутри нет перевода строки.
 * Если содержимое не похоже на математику (нет ни одного из \ ^ _ { } = + * /
 * и это не короткий токен без пробелов), оставляем текст как есть.
 *
 * Одиночная степень/индекс (см$^4$) набирается обычным <sup>/<sub>, а не
 * KaTeX: внутри русского текста KaTeX добавляет лишние поля и ломает
 * межстрочный интервал, а <sup> выглядит ровно как в печати.
 *
 * Безопасность: trust:false запрещает \href, \url, \htmlClass, \includegraphics —
 * проверил, ни ссылок, ни тегов они не создают. При ошибке разбора откат
 * к исходному тексту в <code>, без красных «кракозябр» на экране.
 *
 * Файл должен подключаться ПОСЛЕ marked.min.js и katex.min.js.
 * Точка входа — window.mdToHtml(raw); шаблоны вызывают только её.
 */
(function (global) {
    'use strict';

    /* Защита от повторной регистрации, если файл случайно подключён дважды. */
    var INSTALLED = '__mdMathInstalled';

    var RE_BLOCK = /^[ \t]*\$\$\n?([\s\S]+?)\n?\$\$[ \t]*(?:\n|$)/;
    var RE_BLOCK_START = /(?:^|\n)[ \t]*\$\$/;
    var RE_DISPLAY_INLINE = /^\$\$([^\s$](?:[^$\n]*[^\s$])?)\$\$/;
    var RE_INLINE = /^\$([^\s$](?:[^$\n]*[^\s$])?)\$(?!\$)/;
    var RE_SUP = /^\^\s*\{?([0-9A-Za-z+\-.,]+)\}?$/;
    var RE_SUB = /^_\s*\{?([0-9A-Za-z+\-.,]+)\}?$/;
    var RE_MATHY = /[\\^_{}=+*/]/;
    var RE_BARE = /^[A-Za-z0-9.,\-()]+$/;
    var RE_SPACE = /\s/;

    function esc(text) {
        return String(text).replace(/[&<>"]/g, function (ch) {
            return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[ch];
        });
    }

    /* Похоже ли содержимое долларов на формулу, а не на цену. */
    function looksMath(text) {
        if (RE_MATHY.test(text)) return true;
        if (RE_SPACE.test(text)) return false;
        return RE_BARE.test(text);
    }

    function renderTex(text, display) {
        var katexLib = global.katex;
        if (!katexLib || typeof katexLib.renderToString !== 'function') {
            return '<code class="math-raw">' + esc(text) + '</code>';
        }
        try {
            return katexLib.renderToString(text, {
                displayMode: display,
                throwOnError: false,
                strict: 'ignore',
                trust: false
            });
        } catch (err) {
            return '<code class="math-raw">' + esc(text) + '</code>';
        }
    }

    /* см$^4$ → см⁴; всё остальное — в KaTeX. */
    function inlineTex(text) {
        var m = RE_SUP.exec(text);
        if (m) return '<sup>' + esc(m[1]) + '</sup>';
        m = RE_SUB.exec(text);
        if (m) return '<sub>' + esc(m[1]) + '</sub>';
        return renderTex(text, false);
    }

    var extensions = [
        {
            /* $$ на отдельной строке — выключная формула по центру. */
            name: 'blockMath',
            level: 'block',
            start: function (src) {
                var m = RE_BLOCK_START.exec(src);
                if (!m) return undefined;
                return m.index + m[0].length - 2;
            },
            tokenizer: function (src) {
                var m = RE_BLOCK.exec(src);
                if (!m) return undefined;
                return {type: 'blockMath', raw: m[0], text: m[1].trim()};
            },
            renderer: function (token) {
                return '<div class="math-block">' + renderTex(token.text, true) + '</div>\n';
            }
        },
        {
            /* $...$ строчная, $$...$$ в строке — тоже выключная. */
            name: 'inlineMath',
            level: 'inline',
            start: function (src) {
                var i = src.indexOf('$');
                return i < 0 ? undefined : i;
            },
            tokenizer: function (src) {
                var m = RE_DISPLAY_INLINE.exec(src);
                if (m) return {type: 'inlineMath', raw: m[0], text: m[1], display: true};
                m = RE_INLINE.exec(src);
                if (m && looksMath(m[1])) return {type: 'inlineMath', raw: m[0], text: m[1]};
                return undefined;
            },
            renderer: function (token) {
                if (token.display) {
                    /* <span> с display:block — валиден внутри абзаца, в отличие от <div>. */
                    return '<span class="math-block">' + renderTex(token.text, true) + '</span>';
                }
                return inlineTex(token.text);
            }
        }
    ];

    function install() {
        var markedLib = global.marked;
        if (!markedLib || typeof markedLib.use !== 'function') return false;
        if (global[INSTALLED]) return true;
        markedLib.use({extensions: extensions});
        global[INSTALLED] = true;
        return true;
    }

    /* Единая точка входа для шаблонов и тестов. */
    function mdToHtml(raw) {
        var text = (raw === null || raw === undefined) ? '' : String(raw);
        if (!text) return '';
        var markedLib = global.marked;
        if (!markedLib || typeof markedLib.parse !== 'function') return esc(text);
        install();
        return markedLib.parse(text);
    }

    global.mdToHtml = mdToHtml;
    global.markdownMath = {install: install, looksMath: looksMath, esc: esc};

    /* marked мог ещё не загрузиться — тогда установим при первом вызове. */
    install();
})(typeof window !== 'undefined' ? window : this);
