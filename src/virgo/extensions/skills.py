"""Skills disclosed through the originating task's file access interface.

User skills are trusted instruction configuration. Project skills and forced
skill reads use the captured resource context, including during child setup.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
from pathlib import Path

from ..harness.commands import parse_frontmatter
from ..harness.extensions import ExtensionAPI, Handled


@dataclass
class Skill:
    name: str
    description: str
    path: Path
    access: object = None

    def body(self) -> str:
        data = self.access.read_bytes(self.path) if self.access else self.path.read_bytes()
        if data is None:
            raise OSError('Skill resource is unavailable')
        return parse_frontmatter(data.decode('utf-8'))[1].strip()

    def readable_by(self, access) -> bool:
        if self.access is not None:
            return True  # Project skills were already read through this context during discovery.
        try:
            access.check_read(self.path.resolve())
        except (OSError, RuntimeError):
            return False
        return True


def discover(roots: list[Path], *, access=None) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    for root in roots:
        try:
            files = (p for p, _ in access.walk_files(root, set(), max_depth=2)
                     if p.name == 'SKILL.md' and len(p.relative_to(root).parts) == 2) if access else root.glob('*/SKILL.md')
            files = sorted(files)
        except OSError:
            continue
        real_root = root.resolve()
        for file in files:
            try:
                file.resolve().relative_to(real_root)
                data = access.read_bytes(file) if access else file.read_bytes()
                if data is None:
                    continue
                meta, body = parse_frontmatter(data.decode('utf-8'))
            except (OSError, ValueError):
                continue
            name = str(meta.get('name') or file.parent.name).strip()
            if not name:
                continue
            description = ' '.join(str(meta.get('description') or '').split())
            if not description:
                description = next((line.strip('# ').strip() for line in body.splitlines() if line.strip()), '')
            skills[name] = Skill(name, description, file, access)
    return skills


def setup(api: ExtensionAPI) -> None:
    trusted = discover([api.paths.user / 'skills'])
    api.services['skills'] = trusted

    def catalog(access, *, refresh_user=False):
        nonlocal trusted
        if refresh_user:
            trusted = discover([api.paths.user / 'skills'])
        workspace = access.workspace
        available = {**trusted, **discover([workspace / '.virgo' / 'skills', workspace / '.agents' / 'skills'], access=access)}
        api.services['skills'] = available  # Derived display state; never an authority source.
        return available

    def section(context):
        access = context.execution_context
        available = catalog(access)
        if not available:
            return None
        items = []
        private_skills = False
        for skill in available.values():
            name = escape(skill.name, quote=False)
            description = escape(skill.description, quote=False)
            if skill.readable_by(access):
                source = f'<location>{escape(str(skill.path), quote=False)}</location>'
            else:
                source = f'<user_command>/skill:{name}</user_command>'
                private_skills = True
            items.append(f'<skill><name>{name}</name><description>{description}</description>{source}</skill>')
        guidance = 'Read a skill\'s SKILL.md before using it. Paths mentioned inside a skill are relative to the skill\'s directory.\n'
        if private_skills:
            guidance = ('Read SKILL.md for skills that show a location. '
                        'Paths mentioned inside a skill are relative to the skill\'s directory.\n')
            if context.role == 'subagent':
                guidance += 'Ask the parent to have the user run a listed skill command and share the relevant instructions.\n'
            else:
                guidance += 'Ask the user to run a listed skill command to load a private user skill.\n'
        entries = '\n'.join(items)
        return ('<skills>\nSkills provide optional specialized instructions. '
                f'{guidance}<available_skills>\n{entries}\n</available_skills>\n</skills>')

    api.add_runtime_system_section('skills', section, order=40)

    def on_input(text, session):
        picker = (text == '/skills' or text.startswith('/skills ')) and api.ui.interactive
        if not picker and not text.startswith('/skill:'):
            return None
        access = session.main.execution_context
        available = catalog(access, refresh_user=True)
        if picker:
            if not available:
                return Handled(api.t('features.skills.empty'))
            name = api.ui.select(api.t('features.skills.choose'), sorted(available))
            if name is None:
                return Handled()
            offered = available.get(name)
            # The menu may have stayed open while a skill was removed or shadowed.
            access = session.main.execution_context
            skill = catalog(access, refresh_user=True).get(name)
            if offered is None or skill is None or skill.path != offered.path:
                return Handled(api.t('features.skills.unavailable', name=name), is_error=True)
            args = text[len('/skills'):]
        else:
            invocation = text[len('/skill:'):].strip()
            names = (name for name in available if invocation.startswith(name)
                     and (len(invocation) == len(name) or invocation[len(name)].isspace()))
            name = max(names, key=len, default=None)
            if name is None:
                return Handled(api.t('features.skills.unknown', name=invocation,
                                     available=', '.join(available) or api.t('features.skills.none')), is_error=True)
            skill = available[name]
            args = invocation[len(name):]
        try:
            body = skill.body()
        except OSError as error:
            return Handled(f'Skill resource denied: {error}', is_error=True)
        if skill.readable_by(access):
            opening = f'<skill name="{skill.name}" location="{skill.path}">\nPaths are relative to {skill.path.parent}.'
        else:
            opening = (f'<skill name="{skill.name}">\nRelative paths refer to the private skill directory. '
                       'Ask the user to provide any needed companion files in the workspace.')
        block = f'{opening}\n\n{body}\n</skill>'
        return f'{block}\n\n{args.strip()}' if args.strip() else block

    api.on('input', on_input, priority=10)

    def command(session, args):
        available = catalog(session.main.execution_context, refresh_user=True)
        if not available:
            api.ui.print(api.t('features.skills.empty'))
            return
        api.ui.print('\n'.join(f'  {skill.name:<20} {skill.description}' for skill in available.values()))

    api.register_command('skills', command, 'choose an available skill, or list skills in print mode',
                         description_key='features.commands.skills')
