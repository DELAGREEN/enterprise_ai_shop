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

    /* ---------- Очистка HTML для админки ----------
       В журнале показываются сообщения всех пользователей, поэтому сырой
       HTML из вопроса выполнился бы в браузере администратора: любой мог
       написать «<img src=x onerror=...>» и получить чужую сессию. marked
       пропускает HTML как есть, значит после разбора нужен allowlist.
       Стили оставляем только внутри формул: KaTeX строит вёрстку на
       inline-стилях, без них дроби и индексы развалятся, а его разметку
       генерируем мы сами, не пользователь. */
    var ALLOWED_TAGS = {
        P: 1, BR: 1, HR: 1, DIV: 1, SPAN: 1, STRONG: 1, B: 1, EM: 1, I: 1,
        U: 1, S: 1, DEL: 1, CODE: 1, PRE: 1, UL: 1, OL: 1, LI: 1,
        H1: 1, H2: 1, H3: 1, H4: 1, H5: 1, H6: 1, BLOCKQUOTE: 1,
        TABLE: 1, THEAD: 1, TBODY: 1, TFOOT: 1, TR: 1, TH: 1, TD: 1,
        SUP: 1, SUB: 1, A: 1, IMG: 1, FIGURE: 1, FIGCAPTION: 1
    };
    /* Теги, которые не показываем даже текстом: их содержимое — не текст. */
    var DROP_TAGS = {
        SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, IFRAME: 1, OBJECT: 1, EMBED: 1,
        LINK: 1, META: 1, BASE: 1, FORM: 1, INPUT: 1, BUTTON: 1,
        TEXTAREA: 1, SELECT: 1, OPTION: 1, TEMPLATE: 1
    };
    var RE_SAFE_CLASS = /^[A-Za-z0-9_\-\s]+$/;
    var RE_SAFE_HREF = /^(?:https?:\/\/|mailto:|\/|#)/i;
    var RE_SAFE_SRC = /^(?:\/media\/|\/icons\/|\/static\/|\/branding\/|data:image\/)/i;
    /* Немного атрибутов разметки: без них таблицы и списки теряют вид. */
    var KEEP_ATTRS = {alt: 1, title: 1, colspan: 1, rowspan: 1, align: 1, start: 1};

    function cleanAttrs(el, inMath) {
        var attrs = Array.prototype.slice.call(el.attributes || []);
        for (var i = 0; i < attrs.length; i++) {
            var name = attrs[i].name.toLowerCase();
            var value = attrs[i].value;
            if (name.indexOf('on') === 0) { el.removeAttribute(attrs[i].name); continue; }
            if (name === 'style') {
                if (!inMath) el.removeAttribute('style');
                continue;
            }
            if (name === 'class') {
                if (!RE_SAFE_CLASS.test(value)) el.removeAttribute('class');
                continue;
            }
            if (name === 'href') {
                if (!RE_SAFE_HREF.test(value.trim())) el.removeAttribute('href');
                continue;
            }
            if (name === 'src') {
                if (!RE_SAFE_SRC.test(value.trim())) el.removeAttribute('src');
                continue;
            }
            if (!KEEP_ATTRS[name]) el.removeAttribute(attrs[i].name);
        }
        if (el.tagName === 'A' && el.getAttribute('href')) {
            el.setAttribute('rel', 'noopener noreferrer nofollow');
        }
    }

    function scrub(node, inMath, doc) {
        var kids = Array.prototype.slice.call(node.childNodes || []);
        for (var i = 0; i < kids.length; i++) {
            var el = kids[i];
            if (el.nodeType === 3) continue;            // текст
            if (el.nodeType !== 1) { node.removeChild(el); continue; }
            var tag = el.tagName;
            if (DROP_TAGS[tag]) { node.removeChild(el); continue; }
            if (!ALLOWED_TAGS[tag]) {
                /* Неизвестный тег разворачиваем в текст, чтобы содержимое
                   не пропало: так видно, что именно прислал пользователь. */
                node.replaceChild(doc.createTextNode(el.textContent || ''), el);
                continue;
            }
            var cls = el.getAttribute('class') || '';
            var mathHere = inMath || cls.indexOf('katex') >= 0;
            cleanAttrs(el, mathHere);
            scrub(el, mathHere, doc);
        }
    }

    function sanitizeHtml(html) {
        if (!html) return '';
        if (typeof global.DOMParser !== 'function') {
            /* Без DOMParser очистить нечем — лучше показать текстом. */
            return esc(html);
        }
        /* DOMParser не исполняет скрипты и не грузит картинки: документ
           живёт в памяти без browsing context. */
        var doc = new global.DOMParser().parseFromString(html, 'text/html');
        if (!doc || !doc.body) return esc(html);
        scrub(doc.body, false, doc);
        return doc.body.innerHTML;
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

    /* Единая точка входа для шаблонов и тестов.
       options.sanitize — вычистить HTML allowlist'ом (админка: там видны
       сообщения всех пользователей, см. комментарий у sanitizeHtml). */
    function mdToHtml(raw, options) {
        var text = (raw === null || raw === undefined) ? '' : String(raw);
        if (!text) return '';
        var markedLib = global.marked;
        if (!markedLib || typeof markedLib.parse !== 'function') return esc(text);
        install();
        var html = markedLib.parse(text);
        if (options && options.sanitize) return sanitizeHtml(html);
        return html;
    }

    /* Короткий псевдоним: в шаблонах читается лучше, чем опция. */
    function mdToHtmlSafe(raw) {
        return mdToHtml(raw, {sanitize: true});
    }

    global.mdToHtml = mdToHtml;
    global.mdToHtmlSafe = mdToHtmlSafe;
    global.markdownMath = {
        install: install,
        looksMath: looksMath,
        esc: esc,
        sanitizeHtml: sanitizeHtml
    };

    /* marked мог ещё не загрузиться — тогда установим при первом вызове. */
    install();
})(typeof window !== 'undefined' ? window : this);
