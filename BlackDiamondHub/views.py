from bdh_sdk.units import units
from django.shortcuts import render
from social_django.utils import load_strategy
from social_core.backends.spotify import SpotifyOAuth2

from display.views import home_theme
from hub import home_edit, layout_store
from hub.modes import current_stay, resolve_mode, tiles_for_mode, welcome
from hub.plugins import GUEST
from hub.guest_access import view_signature
from hub.status import lodge_card
from hub.views import PAGE_TIMEOUT, home_data
from hub_settings import assistant_switch


def _guest_sections(mode, sections, card):
    """A guest's sections, with the lodge card's own section kept when the card
    has something to show even if no shared app shares it (#469: the card is
    always shown to guests)."""
    if mode != GUEST or not card or any(t['kind'] == 'lodge' for _, _, tiles in sections for t in tiles):
        return sections
    keep = {key for key, _, _ in sections}
    return [(key, title, tiles) for key, title, tiles in tiles_for_mode(mode, include_empty=True)
            if key in keep or any(t['kind'] == 'lodge' for t in tiles)]


def _empty_home(mode, sections, card):
    """What a guest gets when there's nothing to tap and no card (#469, UX):
    a welcome, and the wake word only while the voice assistant is on and
    the hub can read which word the voice app is set to (never a guess)."""
    if mode != GUEST or card or any(tiles for _, _, tiles in sections):
        return None
    assistant = assistant_switch.for_page()
    return {'wake': assistant_switch.wake_phrase() if assistant and assistant['enabled'] else ''}


def landing_page(request):
    mode = resolve_mode(request)
    card = lodge_card(mode)
    edit = None
    if home_edit.can_edit(request.user):
        # One read of the layout: the tiles and the editor's starting point match.
        value, rev = layout_store.read()
        sections = tiles_for_mode(mode, layout=value or {})
        edit = home_edit.page_context(request, value, rev)
    else:
        sections = tiles_for_mode(mode)
    stay = current_stay(request)
    sections = _guest_sections(mode, sections, card)

    def holding(kind):
        return next((key for key, _, tiles in sections if any(t['kind'] == kind for t in tiles)), None)

    context = {
        'hub_mode': mode,
        'hub_sections': sections,
        'hub_card': card,
        # A guest with nothing to tap and no card: the welcome screen instead.
        'hub_empty': _empty_home(mode, sections, card),
        # Status lines and quick actions, so they show without waiting on a poll.
        'hub_home': home_data(mode, timeout=PAGE_TIMEOUT),
        # Without a card app, staying guests still get the plain welcome line.
        'hub_welcome': welcome(stay) if mode == GUEST and stay and not card else None,
        # It heads the pane with the lodge card, else the first pane.
        'hub_welcome_key': holding('lodge') or next((key for key, _, _ in sections), None),
        'hub_theme': home_theme(),
        'hub_imperial': units().imperial,
        # The title-bar voice assistant switch; None hides it (no voice app).
        'hub_assistant': assistant_switch.for_page(),
        # The word the voice app listens for, as the UX-2 wake line reads it ("" unknown).
        'hub_wake': assistant_switch.wake_phrase(),
        # What this viewer may see; the page drops tiles when it changes (#469).
        'hub_view_sig': view_signature(mode),
        # Press-and-hold editing; None for anyone but an admin (no edit code is sent).
        'hub_edit': edit,
    }
    return render(request, 'index.html', context)


def refresh_spotify_token(user):
    social_auth = user.social_auth.get(provider='spotify')
    strategy = load_strategy()
    spotify_backend = SpotifyOAuth2(strategy=strategy)

    # Check if the token has expired
    if spotify_backend.access_token_expired(social_auth):
        new_token = spotify_backend.refresh_token(social_auth.extra_data['refresh_token'])
        social_auth.extra_data['access_token'] = new_token['access_token']
        social_auth.save()
        return new_token['access_token']
    return social_auth.extra_data['access_token']

