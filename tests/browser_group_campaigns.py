"""Optional browser smoke check: python tests/browser_group_campaigns.py.

Uses an isolated temporary database; never connects to Telegram.
Requires Playwright and its Chromium browser in the development environment.
"""
import re
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flask import Flask, render_template, session
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler
from group_campaigns import CampaignStore, register_campaign_routes


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def run():
    with tempfile.TemporaryDirectory() as directory:
        app = Flask(__name__, template_folder=str(ROOT / 'templates'), static_folder=str(ROOT / 'static'))
        app.secret_key = 'browser-test-only'

        class Sessions:
            def load_sessions(self, **kwargs):
                return [{'session_name': 'test.session', 'first_name': 'Sessão', 'last_name': 'de teste', 'phone': '+5500000000000', 'active': True}]

        register_campaign_routes(app, lambda function: function,
                                 lambda username: {'data_dir': directory}, lambda username: Sessions(),
                                 lambda: (None, None), lambda *args, **kwargs: (False, 'Test mode'),
                                 lambda *args, **kwargs: None, lambda username: {})

        @app.route('/api/sessions')
        def sessions():
            return {'sessions': Sessions().load_sessions()}

        @app.route('/')
        def page():
            session['username'] = 'test'
            styles = '\n'.join(re.findall(r'<style[^>]*>.*?</style>', (ROOT / 'templates/index.html').read_text(encoding='utf-8'), re.S))
            return ('<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/static/estilos-base.css">'
                    + styles + render_template('interface_assets.html') + '<link rel="stylesheet" href="/static/studio.css"></head><body data-design="studio" data-theme="dark"><a href="#" class="menu-item" data-tab="comingSoon">Tarefas de grupos</a><main class="main-content">'
                    + render_template('group_campaigns.html') + '</main><script>function showNotification(){};'
                    'document.getElementById("comingSoon").classList.add("active");</script>'
                    '<script src="/static/group_campaigns.js"></script></body></html>')

        server = make_server('127.0.0.1', 0, app, request_handler=QuietHandler, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True, channel=__import__('os').environ.get('CAMPAIGN_BROWSER_CHANNEL') or None)
                page = browser.new_page(viewport={'width': 1280, 'height': 900})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}')
                page.locator('[data-tab="comingSoon"]').click()
                page.locator('#campaign-sessions option').wait_for(state='attached')
                assert page.locator('#campaign-lead-total').count() == 0
                page.locator('#campaign-monitor').wait_for(state='hidden')
                assert page.locator('#campaign-builder').is_visible()
                assert page.locator('.gc-session-identity strong').inner_text() == 'Sessão de teste'
                assert page.locator('.gc-session-identity small').inner_text() == '+5500000000000'
                page.locator('#campaign-name').fill('Tarefa de teste')
                page.locator('#campaign-session-options input[value="test.session"]').check()
                assert page.locator('#campaign-delay-min').is_visible()
                assert page.locator('#campaign-delay-max').is_visible()
                page.locator('#campaign-delay-min').fill('1')
                page.locator('#campaign-delay-max').fill('29')
                page.locator('#campaign-warming').select_option('yes')
                page.locator('#campaign-phrases-file').set_input_files({'name': 'frases.txt', 'mimeType': 'text/plain', 'buffer': 'Olá\nBem-vindo'.encode()})
                page.wait_for_function('document.getElementById("campaign-phrases").value.includes("Bem-vindo")')
                page.locator('#campaign-names-file').set_input_files({'name': 'grupos.txt', 'mimeType': 'text/plain', 'buffer': '\n'.join(f'Comunidade Especial {i}' for i in range(10)).encode()})
                page.wait_for_function('document.getElementById("campaign-names").value.includes("Comunidade Especial 9")')
                assert page.locator('#campaign-count').input_value() == '10'
                assert page.locator('#campaign-count').is_disabled()
                page.locator('#campaign-leads-file').set_input_files({'name': 'initial.txt', 'mimeType': 'text/plain', 'buffer': b'@initial_person'})
                assert not page.locator('#campaign-import-options').is_visible()
                page.locator('#campaign-save-button').click()
                page.locator('#campaign-list .gc-task').wait_for()
                page.wait_for_function('document.querySelector(".gc-task-lead-count").textContent === "1"')
                assert page.locator('#campaign-list details[data-detail^="group-"]').count() == 10
                assert page.locator('.gc-group-title').first.text_content() == 'Comunidade Especial 0', repr(page.locator('.gc-group-title').first.text_content())
                page.locator('.gc-task-disclosure').evaluate('(node) => node.open = true')
                page.get_by_role('button', name='Editar tarefa', exact=True).click()
                page.wait_for_function('document.getElementById("campaign-editor-title").textContent.includes("Editar tarefa #")')
                page.locator('#campaign-leads-file').set_input_files({'name': 'leads.json', 'mimeType': 'application/json', 'buffer': b'{"members":[{"id":123,"username":"lead_test"}]} '})
                assert page.locator('#campaign-import-options').is_visible()
                page.locator('[name="campaign-import-mode" ][value="append" ]').check()
                page.locator('#campaign-save-button').click()
                page.wait_for_function('document.querySelector(".gc-task-lead-count").textContent === "2"')
                page.locator('.gc-task-disclosure').evaluate('(node) => node.open = true')
                page.get_by_role('button', name='Editar tarefa', exact=True).click()
                page.wait_for_function('document.getElementById("campaign-editor-title").textContent.includes("Editar tarefa #")')
                page.locator('#campaign-leads-file').set_input_files({'name': 'replacement.txt', 'mimeType': 'text/plain', 'buffer': b'@replacement_person'})
                page.locator('[name="campaign-import-mode"][value="replace"]').check()
                page.locator('#campaign-save-button').click()
                page.wait_for_function('document.querySelector(".gc-task-lead-count").textContent === "1"')
                page.locator('.gc-group-list > summary').click()
                page.locator('details[data-detail="group-1"] > summary').click()
                group = page.locator('form[data-group="1"]')
                group.locator('[name="daily_limit"]').fill('12')
                group.locator('button[value="limit"]').click()
                page.wait_for_function('document.querySelector("details[data-detail=group-1] summary").textContent.includes("/12")')
                group.locator('.gc-replace > summary').click()
                group.locator('[name="title"]').fill('Grupo substituto')
                group.locator('button[value="replace"]').click()
                page.wait_for_function('document.getElementById("campaign-list").textContent.includes("Grupo substituto")')
                assert page.locator('#campaign-list details[data-detail^="group-"]').count() == 10
                page.set_viewport_size({'width': 390, 'height': 844})
                page.locator('#campaign-new').click()
                assert page.locator('#campaign-save-button').is_visible()
                page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth')
                import os
                if os.environ.get('CAMPAIGN_SCREENSHOT_DIR'):
                    output = Path(os.environ['CAMPAIGN_SCREENSHOT_DIR'])
                    page.screenshot(path=str(output / 'campaign-mobile.png'), full_page=True)
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                    page.screenshot(path=str(output / 'campaign-desktop.png'), full_page=True)
                    page.evaluate('document.body.dataset.theme = "dark"')
                    page.screenshot(path=str(output / 'campaign-dark.png'), full_page=True)
                page.locator('#campaign-view-list').click()
                page.locator('.gc-task-disclosure').evaluate('(node) => node.open = true')
                page.get_by_role('button', name='Editar tarefa', exact=True).click()
                page.wait_for_function('document.getElementById("campaign-name").value === "Tarefa de teste"')
                assert page.locator('#campaign-count').is_disabled()
                assert page.locator('#campaign-delay-min').input_value() == '1'
                assert page.locator('#campaign-delay-max').input_value() == '29'
                page.locator('#campaign-name').fill('Tarefa editada')
                page.locator('#campaign-limit').fill('37')
                page.locator('#campaign-save-button').click()
                page.wait_for_function('document.querySelector(".gc-task h3").textContent === "Tarefa editada"')
                assert page.locator('.gc-task').count() == 1
                page.locator('.gc-task-disclosure').evaluate('(node) => node.open = true')
                page.get_by_role('button', name='Editar tarefa', exact=True).click()
                page.wait_for_function('document.getElementById("campaign-limit").value === "37"')
                page.locator('#campaign-cancel-edit').click()
                assert page.locator('#campaign-builder').is_hidden()
                assert page.locator('#campaign-monitor').is_visible()
                page.locator('#campaign-task-search').fill('no-match')
                assert page.locator('.gc-task').is_hidden()
                assert page.locator('#campaign-filter-empty').is_visible()
                page.locator('#campaign-task-search').fill('editada')
                assert page.locator('.gc-task').is_visible()
                page.locator('#campaign-task-filter').select_option('running')
                assert page.locator('.gc-task').is_hidden()
                page.locator('#campaign-task-filter').select_option('paused')
                assert page.locator('.gc-task').is_visible()
                page.locator('#campaign-task-search').fill('')
                page.locator('#campaign-task-filter').select_option('')
                if os.environ.get('CAMPAIGN_SCREENSHOT_DIR'):
                    page.locator('.gc-group-list').evaluate('(node) => node.open = false')
                    page.set_viewport_size({'width': 1440, 'height': 1000})
                    page.wait_for_function('document.querySelector(".main-content").getBoundingClientRect().width > 900')
                    page.screenshot(path=str(output / 'workspace-tasks-desktop.png'), full_page=True)
                    page.set_viewport_size({'width': 390, 'height': 844})
                    page.wait_for_function('document.querySelector(".main-content").getBoundingClientRect().width >= 350')
                    page.screenshot(path=str(output / 'workspace-tasks-mobile.png'), full_page=True)
                # New server events must appear without refreshing the task.
                log_store = CampaignStore(directory)
                old_summary = 'Grupo 4: executor ativo · 0 tentativa(s) em andamento · 5 espera Telegram.'
                log_store.event(1, old_summary)
                log_store.event(1, 'Evento SSE de teste: convite em andamento')
                page.locator('.gc-history').evaluate('(node) => node.open = true')
                page.get_by_text('Evento SSE de teste: convite em andamento', exact=True).wait_for()
                assert page.get_by_text(old_summary, exact=True).count() == 0
                page.reload()
                page.locator('.gc-task-disclosure > summary').click()
                page.locator('.gc-history').evaluate('(node) => node.open = true')
                page.get_by_text('Evento SSE de teste: convite em andamento', exact=True).wait_for()
                assert page.get_by_text(old_summary, exact=True).count() == 0
                page.locator('[data-log-search="1"]').fill('Evento SSE')
                assert page.locator('.gc-log').count() == 1
                page.locator('[data-log-search="1"]').fill('')
                page.get_by_role('button', name='Limpar logs', exact=True).click()
                page.wait_for_function('document.querySelector(".gc-log-count").textContent === "0"')
                page.locator('#campaign-refresh').click()
                page.wait_for_function('document.querySelector(".gc-log-count").textContent === "0"')
                log_store.event(1, 'Novo evento depois de limpar')
                page.get_by_text('Novo evento depois de limpar', exact=True).wait_for()
                assert page.get_by_text('Evento SSE de teste: convite em andamento', exact=True).count() == 0
                assert not page.locator('.gc-controls').evaluate('(node) => node.open')
                if os.environ.get('CAMPAIGN_SCREENSHOT_DIR'):
                    page.locator('.gc-task').screenshot(path=str(output / 'task-compact.png'))
                page.locator('.gc-controls > summary').click()
                assert page.locator('button[data-action="import-leads"]').is_visible()
                page.locator('.gc-controls > summary').click()
                # Simulate a created group and a confirmed transfer; never contact Telegram.
                store = CampaignStore(directory)
                owner_group = store.groups(1)[0]
                gid = owner_group['id']
                store.group_update(gid, status='ready', channel_id='123', access_hash='456', creator='test.session')
                page.locator('#campaign-refresh').click()
                owner_details = page.locator(f'details[data-detail="owner-{gid}"]')
                owner_details.wait_for(state='attached')
                page.locator('.gc-group-list').evaluate('(node) => node.open = true')
                page.locator(f'details[data-detail="group-{gid}"]').evaluate('(node) => node.open = true')
                owner_details.locator('summary').click()
                assert 'Beta' in owner_details.locator('summary').inner_text()
                def member_count(route):
                    import time
                    updated = time.time()
                    with store.db() as conn:
                        conn.execute('INSERT OR REPLACE INTO group_member_counts(group_id,count,updated) VALUES(?,?,?)', (gid, 237, updated))
                    route.fulfill(json={'success': True, 'members': {'count': 237, 'updated': updated, 'error': ''}})

                page.route(f'**/api/group-campaigns/1/groups/{gid}/members', member_count)
                page.locator(f'button[data-action="members"][data-group-id="{gid}"]').click()
                page.wait_for_function('(gid) => document.querySelector(`[data-detail="group-${gid}"] summary`).textContent.includes("237 membros")', arg=gid)
                assert 'Consultado em' in page.locator(f'details[data-detail="group-{gid}"] .gc-members').inner_text()
                owner_form = page.locator(f'form[data-owner="{gid}"]')
                owner_form.locator('[name="username"]').fill('@new_owner')
                owner_form.locator('[name="password"]').fill('test-password')
                assert owner_form.locator('[name="password"]').get_attribute('type') == 'password'
                assert not owner_form.evaluate('(form) => form.checkValidity()')
                owner_form.locator('[name="confirmed"]').check()
                page.locator('#campaign-refresh').click()
                assert owner_form.locator('[name="password"]').input_value() == 'test-password'

                def transfer(route):
                    data = route.request.post_data_json
                    assert data == {'username': '@new_owner', 'password': 'test-password', 'confirmed': True}
                    store.begin_ownership(gid, 'new_owner', 2, 456)
                    store.finish_ownership(gid, 'confirmed')
                    route.fulfill(json={'success': True, 'status': 'confirmed', 'message': 'Posse transferida para @new_owner.'})

                page.route(f'**/api/group-campaigns/1/groups/{gid}/ownership', transfer)
                owner_form.locator('button').click()
                page.wait_for_function('(gid) => document.querySelector(`[data-detail="owner-${gid}"]`).textContent.includes("Posse transferida")', arg=gid)
                assert page.locator(f'form[data-owner="{gid}"]').count() == 0
                page.wait_for_function('document.documentElement.scrollWidth <= window.innerWidth')
                delete_group = store.groups(1)[1]
                delete_gid = delete_group['id']
                store.group_update(delete_gid, status='ready', channel_id='789', access_hash='987', creator='test.session')
                page.locator('#campaign-refresh').click()
                delete_details = page.locator(f'details[data-detail="delete-{delete_gid}"]')
                delete_details.wait_for(state='attached')
                page.locator('.gc-group-list').evaluate('(node) => node.open = true')
                page.locator(f'details[data-detail="group-{delete_gid}"]').evaluate('(node) => node.open = true')
                delete_details.locator('summary').click()
                delete_button = delete_details.locator('button')
                page.once('dialog', lambda dialog: dialog.dismiss())
                delete_button.click()
                assert len(store.groups(1)) == 10

                def delete_from_telegram(route):
                    assert route.request.method == 'DELETE'
                    assert route.request.post_data_json == {'confirmed': True, 'title': delete_group['title'], 'channel_id': '789'}
                    store.begin_group_deletion(1, delete_gid)
                    store.finish_group_deletion(1, delete_gid, 'confirmed')
                    route.fulfill(json={'success': True, 'message': 'Grupo excluído do Telegram e removido do painel.'})

                page.route(f'**/api/group-campaigns/1/groups/{delete_gid}', delete_from_telegram)
                page.once('dialog', lambda dialog: dialog.accept())
                delete_button.click()
                page.wait_for_function('(gid) => !document.querySelector(`[data-detail="group-${gid}"]`)', arg=delete_gid)
                assert len(store.groups(1)) == 9
                assert page.locator('#campaign-list details[data-detail^="group-"]').count() == 9
                assert page.locator('.gc-task-lead-count').inner_text() == '1'
                artifact_dir = ROOT / '.runtime' / 'group-task-design'
                artifact_dir.mkdir(parents=True, exist_ok=True)
                for width, height in [(1440, 900), (390, 844)]:
                    page.set_viewport_size({'width': width, 'height': height})
                    page.locator('#campaign-list details').evaluate_all('(nodes) => nodes.forEach(node => node.open = false)')
                    page.locator('.gc-task').scroll_into_view_if_needed()
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    assert page.locator('.gc-task').bounding_box()['height'] < 130
                    assert not page.get_by_role('button', name='Editar tarefa', exact=True).is_visible()
                    timer = page.locator('.gc-task-row [data-gc-clock]').last
                    before = timer.inner_text()
                    page.wait_for_timeout(1200)
                    assert timer.inner_text() != before
                    page.screenshot(path=str(artifact_dir / f'{width}x{height}.png'), full_page=True)
                page.locator('.gc-task-row').focus()
                page.keyboard.press('Enter')
                assert page.get_by_role('button', name='Excluir tarefa', exact=True).is_visible()
                page.once('dialog', lambda dialog: dialog.dismiss())
                page.get_by_role('button', name='Excluir tarefa', exact=True).click()
                assert page.locator('.gc-task').count() == 1
                page.once('dialog', lambda dialog: dialog.accept())
                page.get_by_role('button', name='Excluir tarefa', exact=True).click()
                page.wait_for_function('document.querySelectorAll(".gc-task").length === 0')
                assert page.locator('.gc-task-lead-count').count() == 0
                assert not errors, errors
                browser.close()
                print('Browser smoke passed: create, phrases, import, edit, replace, ownership, deletion cancel/confirm, mobile viewport.')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    run()
