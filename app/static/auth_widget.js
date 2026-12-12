/**
 * auth_widget.js — Zone profil compacte dans l'en-tête.
 *
 * Bascule côté client entre :
 *  - un mini-formulaire de connexion (non connecté) ;
 *  - le nom d'utilisateur + lien vers la page de profil (connecté).
 *
 * La session est portée par le cookie httpOnly 'm3c_api_key', posé par
 * /api/auth/login (et /api/auth/register) et lu par /api/auth/me à chaque
 * chargement de page. Le token n'est plus stocké côté client.
 */
(function () {
    'use strict';

    function ready(fn) {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', fn);
        } else { fn(); }
    }

    // Rôles autorisés à voir les liens vers les pages d'administration
    // (doit refléter auth.ADMIN_ROLES côté serveur).
    var ADMIN_ROLES = ['global_admin', 'expert'];

    // Pages de gestion/administration visibles uniquement pour ADMIN_ROLES.
    var ADMIN_NAV_PAGES = [
        'questions_management.html',
        'indexation.html',
        'questions_generation.html',
        'knowledge_items_generation.html',
        'message_evaluator_admin.html',
        'chatbot_admin.html',
        'role_requests.html'
    ];

    function userCanSeeAdminPages(user) {
        return !!(user && ADMIN_ROLES.indexOf(String(user.role || '').toLowerCase()) !== -1);
    }

    function pageOfLink(link) {
        var href = link.getAttribute('href') || '';
        return href.split('?')[0].split('#')[0].split('/').pop() || 'index.html';
    }

    // Masque (ou réaffiche) les liens de navigation vers les pages admin
    // selon le rôle, ainsi que les séparateurs devenus orphelins.
    function updateNavAdminLinks(user) {
        var canSee = userCanSeeAdminPages(user);
        var containers = document.querySelectorAll('.nav-bar');
        containers.forEach(function (bar) {
            var children = Array.prototype.slice.call(bar.querySelectorAll('a.nav-link, .nav-separator'));
            children.forEach(function (el) {
                if (el.classList.contains('nav-separator')) return;
                var page = pageOfLink(el);
                if (ADMIN_NAV_PAGES.indexOf(page) === -1) return;
                el.hidden = !canSee;
            });
            children.forEach(function (el) {
                if (!el.classList.contains('nav-separator')) return;
                var prev = el.previousElementSibling;
                var next = el.nextElementSibling;
                var prevHidden = !prev || prev.hidden || (prev.classList && prev.classList.contains('nav-link-disabled'));
                var nextHidden = !next || next.hidden;
                el.hidden = prevHidden || nextHidden;
            });
        });
    }

    function showLoggedIn(user) {
        var form = document.getElementById('profileLoginForm');
        var loggedIn = document.getElementById('profileLoggedIn');
        var display = document.getElementById('profileUsernameDisplay');
        if (form) form.style.display = 'none';
        if (loggedIn) loggedIn.style.display = 'flex';
        if (display) display.textContent = user.username || user.email || 'Utilisateur';
        updateNavAdminLinks(user);
    }

    function showLoginForm() {
        var form = document.getElementById('profileLoginForm');
        var loggedIn = document.getElementById('profileLoggedIn');
        if (form) form.style.display = 'flex';
        if (loggedIn) loggedIn.style.display = 'none';
        setNavLinksDisabled(true);
        updateNavAdminLinks(null);
    }

    // Grise (ou réactive) les liens de navigation autres que Index / Connexion.
    // Les liens grisés ne sont plus cliquables tant que l'utilisateur n'est pas
    // connecté (la page reste de toute façon protégée côté serveur).
    function setNavLinksDisabled(disabled) {
        var allowed = ['index.html', 'auth.html'];
        var links = document.querySelectorAll('a.nav-link');
        links.forEach(function (link) {
            var href = (link.getAttribute('href') || '');
            var page = href.split('?')[0].split('#')[0].split('/').pop() || 'index.html';
            if (allowed.indexOf(page) !== -1) return;
            if (disabled) {
                link.classList.add('nav-link-disabled');
                link.setAttribute('aria-disabled', 'true');
            } else {
                link.classList.remove('nav-link-disabled');
                link.removeAttribute('aria-disabled');
            }
        });
    }

    function setMessage(text, isError) {
        var el = document.getElementById('profileMessage');
        if (!el) return;
        el.textContent = text || '';
        el.style.color = isError ? '#b74420' : '#28a745';
    }

    // Connexion depuis le mini-formulaire de l'en-tête.
    // Le serveur pose le cookie de session httpOnly en réponse.
    window.profileWidgetLogin = function (event) {
        event.preventDefault();
        var username = (document.getElementById('profileUsername') || {}).value;
        var password = (document.getElementById('profilePassword') || {}).value;
        var btn = document.getElementById('profileLoginBtn');
        if (btn) btn.disabled = true;
        setMessage('', false);
        fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ username: (username || '').trim(), password: password || '' })
        }).then(function (resp) {
            return resp.json().then(function (data) {
                if (!resp.ok) throw new Error(data.detail || 'Connexion échouée');
                showLoggedIn(data.user);
                setNavLinksDisabled(false);
                setMessage('Connecté', false);
                document.dispatchEvent(new CustomEvent('profile-widget-login', { detail: data.user }));
            });
        }).catch(function (err) {
            setMessage(err.message, true);
        }).finally(function () {
            if (btn) btn.disabled = false;
        });
        return false;
    };

    // Déconnexion depuis l'en-tête : le serveur révoque le token et efface le cookie.
    window.profileWidgetLogout = function () {
        fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' }).finally(function () {
            showLoginForm();
            setMessage('', false);
        });
    };

    // --- Menu burger de la navigation ---
    // La nav (.nav-bar > .header-nav/.nav-links) est repliée par défaut ;
    // le bouton #navBurger ouvre/ferme le panneau déroulant (.nav-open).
    // Fermeture au clic à l'extérieur, sur Échap, ou après un clic sur un lien.
    function getNavBar() {
        return document.querySelector('.nav-bar');
    }

    function setNavMenu(open) {
        var bar = getNavBar();
        var btn = document.getElementById('navBurger');
        if (!bar) return;
        bar.classList.toggle('nav-open', open);
        if (btn) {
            btn.setAttribute('aria-expanded', open ? 'true' : 'false');
            btn.setAttribute('aria-label', open ? 'Fermer le menu de navigation' : 'Ouvrir le menu de navigation');
        }
    }

    window.toggleNavMenu = function (event) {
        if (event) event.preventDefault();
        var bar = getNavBar();
        if (!bar) return false;
        setNavMenu(!bar.classList.contains('nav-open'));
        return false;
    };

    document.addEventListener('click', function (event) {
        var bar = getNavBar();
        if (!bar || !bar.classList.contains('nav-open')) return;
        if (!bar.contains(event.target)) setNavMenu(false);
    });

    document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape') setNavMenu(false);
    });

    document.addEventListener('click', function (event) {
        var bar = getNavBar();
        if (!bar) return;
        var link = event.target && event.target.closest ? event.target.closest('.nav-bar a.nav-link') : null;
        if (link) setNavMenu(false);
    });

    // Au chargement : le cookie de session est envoyé automatiquement avec la requête.
    ready(function () {
        var widget = document.getElementById('profileWidget');
        if (!widget) return; // page sans zone profil
        fetch('/api/auth/me', { credentials: 'same-origin' })
            .then(function (resp) {
                if (!resp.ok) throw new Error('session invalide');
                return resp.json();
            })
            .then(function (data) { showLoggedIn(data.user); })
            .catch(function () { showLoginForm(); });
        document.addEventListener('profile-widget-login', function () {
            setNavLinksDisabled(false);
        });
    });
})();
