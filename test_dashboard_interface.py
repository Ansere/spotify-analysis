"""Check the dashboard's template/control contracts without a browser or network."""
from html.parser import HTMLParser
from pathlib import Path
import re


class Template(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.options = {}
        self.tabs = []
        self.buttons = []
        self.select = None

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if 'id' in attrs:
            assert attrs['id'] not in self.ids, f"Duplicate id: {attrs['id']}"
            self.ids[attrs['id']] = (tag, attrs)
        if tag == 'select':
            self.select = attrs.get('id')
            self.options[self.select] = set()
        if tag == 'option' and self.select:
            self.options[self.select].add(attrs['value'])
        if attrs.get('role') == 'tab':
            self.tabs.append(attrs)
        if 'data-setting' in attrs:
            self.buttons.append(attrs)

    def handle_endtag(self, tag):
        if tag == 'select':
            self.select = None


def main():
    html = Path('template.html').read_text(encoding='utf-8')
    parser = Template()
    parser.feed(html)
    js = Path('dashboard.js').read_text(encoding='utf-8')
    required = set(re.findall(r'getElementById\([\'"]([^\'"]+)[\'"]\)', js))
    required -= {'tz-label'}  # Optional legacy label guarded by a null check.
    assert required <= parser.ids.keys(), f"Missing JavaScript targets: {required - parser.ids.keys()}"
    for tab in parser.tabs:
        pane = parser.ids[tab['aria-controls']][1]
        assert pane.get('role') == 'tabpanel'
        assert pane.get('aria-labelledby') == tab['id']
    for button in parser.buttons:
        assert button['data-value'] in parser.options[button['data-setting']], button
    sections = re.findall(r'<section id="([^"]+)"', html)
    assert [s for s in sections if s != 'taste-section'] == [
        'snapshot', 'rankings', 'over-time', 'taste', 'artist', 'recent-plays'
    ], sections
    for id in ['race-speed', 'race-view', 'map-layout', 'map-color', 'walk-card', 'cmp-card']:
        assert id in parser.ids
    assert html.count('<details ') >= 6 and 'Advanced views' in html
    assert '__DATA_JSON__' in html
    print('Interface template checks passed: unique IDs, JS targets, tab relationships, compact settings, section order, and preserved Advanced views.')


if __name__ == '__main__':
    main()
