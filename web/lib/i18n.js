// Site strings: one JSON file per language in web/locales. The recap card
// strings (seasonCard.img*) live in the bot locales, which the renderer reads.
const fs = require('fs');
const path = require('path');
const { config } = require('./config');
const { isApiPath } = require('./security');

const LANGS = ['en', 'ru', 'fr', 'it', 'uk', 'de', 'es', 'pl', 'cs', 'pt', 'zh-CN'];
const LOCALES_DIR = path.join(__dirname, '..', 'locales');

const locales = Object.fromEntries(LANGS.map((lang) => [
    lang, JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, `${lang}.json`), 'utf8')),
]));

function mergeLocale(base, override) {
    if (!override || typeof override !== 'object' || Array.isArray(override)) {
        return override ?? base;
    }
    const out = { ...base };
    for (const [key, val] of Object.entries(override)) {
        const baseVal = base && base[key];
        out[key] = val && typeof val === 'object' && !Array.isArray(val)
            ? mergeLocale(baseVal && typeof baseVal === 'object' ? baseVal : {}, val)
            : val;
    }
    return out;
}

// ?lang= first, then the lang cookie, then English.
function getLang(req) {
    if (req.query.lang && locales[req.query.lang]) return req.query.lang;
    const match = (req.headers.cookie || '').match(/(?:^|;\s*)lang=([\w-]+)/);
    if (match && locales[match[1]]) return match[1];
    return 'en';
}

function lookup(lang, parts) {
    let val = locales[lang];
    for (const p of parts) val = val && val[p];
    return val;
}

// The string for `key` in `lang`, else in English, else the key itself.
function t(lang, key) {
    const parts = key.split('.');
    const val = lookup(lang, parts);
    if (val !== undefined) return val;
    const en = lookup('en', parts);
    return en !== undefined ? en : key;
}

// Sets res.locals.lang, t() (with {name} placeholders) and, for pages, the
// merged locale JSON the client scripts read.
function middleware(req, res, next) {
    const lang = getLang(req);
    if (req.query.lang && locales[req.query.lang]) {
        res.cookie('lang', lang, { maxAge: 365 * 24 * 60 * 60 * 1000, path: '/', sameSite: 'Lax' });
    }
    res.locals.lang = lang;
    res.locals.t = (key, params) => {
        let val = t(lang, key);
        if (params && typeof val === 'string') {
            for (const k of Object.keys(params)) {
                val = val.replace(new RegExp('\\{' + k + '\\}', 'g'), String(params[k]));
            }
        }
        return val;
    };
    res.locals.turnstileSiteKey = config.TURNSTILE_SITE_KEY;
    if (!isApiPath(req.path)) {
        res.locals.localeJson = JSON.stringify(mergeLocale(locales.en, locales[lang]));
    }
    next();
}

module.exports = { LANGS, locales, getLang, t, middleware };
