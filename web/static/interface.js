'use strict';

const layout = document.querySelector('.app-layout');
const navigation = document.getElementById('navigation');
const menuToggle = document.getElementById('menu-toggle');
const header = menuToggle.closest('.top');
const mobileNavigation = window.matchMedia('(max-width: 60rem)');
const links = [...navigation.querySelectorAll('a[href^="#"]')];
let currentView;

function toggleMenu(open) {
  navigation.classList.toggle('is-open', open);
  menuToggle.setAttribute('aria-expanded', String(open));
}

function placeNavigation() {
  toggleMenu(false);
  menuToggle.hidden = !mobileNavigation.matches;
  if (mobileNavigation.matches) header.append(navigation);
  else layout.prepend(navigation);
}

function showView(focus = false) {
  const target = document.getElementById(location.hash.slice(1));
  const anchor = target?.matches('[data-view-anchor]') ? target : null;
  const hash = anchor ? '#' + anchor.closest('main > section').id : location.hash;
  const match = links.find((link) => link.hash === hash) || links[0];
  const view = document.getElementById(match.hash.slice(1));
  for (const link of links) {
    document.getElementById(link.hash.slice(1)).hidden = link !== match;
    if (link === match) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
  document.getElementById('current-group').textContent = match.parentElement.querySelector('p').textContent;
  document.title = `${view.querySelector('h1').textContent} | PelicanNAS`;
  toggleMenu(false);
  if (focus || anchor) {
    if (anchor) anchor.scrollIntoView();
    else if (view !== currentView || target === view) window.scrollTo(0, 0);
    const heading = anchor || view.querySelector('h1');
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
  }
  currentView = view;
}

menuToggle.addEventListener('click', (event) => {
  const open = menuToggle.getAttribute('aria-expanded') === 'false';
  toggleMenu(open);
  if (open && event.detail === 0) links[0].focus();
});
mobileNavigation.addEventListener('change', placeNavigation);
document.querySelector('.skip-link').addEventListener('click', (event) => {
  event.preventDefault();
  document.querySelector('main').focus();
});
for (const link of [...links, document.querySelector('.top .brand')]) {
  link.addEventListener('click', (event) => {
    if (link.hash !== location.hash || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    showView(true);
  });
}
window.addEventListener('hashchange', () => showView(true));
window.addEventListener('pageshow', (event) => { if (event.persisted) location.reload(); });
placeNavigation();
showView();

let activeHelp;
let helpCount = 0;

function createIcon(name) {
  const namespace = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(namespace, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  const use = document.createElementNS(namespace, 'use');
  use.setAttribute('href', `#icon-${name}`);
  svg.append(use);
  return svg;
}

function prepareHelp(hint) {
  hint.id ||= `tooltip-${++helpCount}`;
  hint.className = 'tooltip';
  hint.setAttribute('role', 'tooltip');
  hint.hidden = true;

  const wrapper = document.createElement('span');
  wrapper.className = 'help';
  const trigger = document.createElement('button');
  trigger.className = 'help-trigger';
  trigger.type = 'button';
  trigger.append(createIcon('help'));
  trigger.setAttribute('aria-label', `Hilfe zu ${hint.dataset.help}`);
  trigger.setAttribute('aria-describedby', hint.id);
  trigger.setAttribute('aria-expanded', 'false');
  hint.replaceWith(wrapper);
  wrapper.append(trigger, hint);

  let pinned = false;
  let leaveTimeout;

  function close() {
    clearTimeout(leaveTimeout);
    pinned = false;
    hint.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (activeHelp?.wrapper === wrapper) activeHelp = undefined;
  }

  function show() {
    clearTimeout(leaveTimeout);
    if (activeHelp?.wrapper !== wrapper) activeHelp?.close();
    activeHelp = { wrapper, close };
    hint.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    const anchor = trigger.getBoundingClientRect();
    const { width, height } = hint.getBoundingClientRect();
    const rightEdge = document.documentElement.clientWidth - 12;
    const top = anchor.bottom + height + 8 < window.innerHeight
      ? anchor.bottom + 5 : Math.max(8, anchor.top - height - 5);
    hint.style.left = `${Math.max(12, Math.min(anchor.left, rightEdge - width))}px`;
    hint.style.top = `${top}px`;
  }

  wrapper.addEventListener('pointerenter', (event) => {
    if (event.pointerType === 'mouse') show();
  });
  wrapper.addEventListener('pointerleave', (event) => {
    if (event.pointerType === 'mouse' && !pinned && !trigger.matches(':focus-visible')) {
      leaveTimeout = setTimeout(close, 150);
    }
  });
  trigger.addEventListener('focus', () => { if (trigger.matches(':focus-visible')) show(); });
  trigger.addEventListener('blur', close);
  trigger.addEventListener('click', () => {
    if (pinned) close();
    else {
      pinned = true;
      show();
    }
  });
}

function createHelp(label, explanation) {
  const wrapper = document.createElement('span');
  const hint = document.createElement('span');
  hint.dataset.help = label;
  hint.textContent = explanation;
  wrapper.append(hint);
  prepareHelp(hint);
  return wrapper.firstElementChild;
}

document.querySelectorAll('.help-hint').forEach(prepareHelp);
document.addEventListener('pointerdown', (event) => {
  if (!activeHelp?.wrapper.contains(event.target)) activeHelp?.close();
  if (!header.contains(event.target) && navigation.classList.contains('is-open')) toggleMenu(false);
});
document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  if (activeHelp) activeHelp.close();
  else if (navigation.classList.contains('is-open')) {
    toggleMenu(false);
    menuToggle.focus();
  }
});
window.addEventListener('scroll', () => activeHelp?.close(), { passive: true });
window.addEventListener('resize', () => activeHelp?.close());
