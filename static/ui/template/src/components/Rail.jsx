import { Box, Typography } from '@mui/material'
import PlayCircleOutline from '@mui/icons-material/PlayCircleOutline'
import TuneOutlined from '@mui/icons-material/TuneOutlined'
import LayersOutlined from '@mui/icons-material/LayersOutlined'
import StorageOutlined from '@mui/icons-material/StorageOutlined'
import ChatBubbleOutline from '@mui/icons-material/ChatBubbleOutline'
import SettingsOutlined from '@mui/icons-material/SettingsOutlined'
import FactCheckOutlined from '@mui/icons-material/FactCheckOutlined'
import LockOutlined from '@mui/icons-material/LockOutlined'

const MAIN_ITEMS = [
  { id: 'runs', label: 'Runs', Icon: PlayCircleOutline },
  { id: 'configs', label: 'Configs', Icon: TuneOutlined },
  { id: 'contexts', label: 'Contexts', Icon: LayersOutlined },
  { id: 'sources', label: 'Sources', Icon: StorageOutlined },
  { id: 'chat', label: 'Chat', Icon: ChatBubbleOutline },
]

function NavItem({ id, label, Icon, active, hint }) {
  return (
    <Box
      component="a"
      href={`#${id}`}
      aria-current={active ? 'page' : undefined}
      sx={theme => ({
        display: 'flex', alignItems: 'center', gap: 1.5, px: 1.5, py: 1, borderRadius: 2, position: 'relative',
        color: active ? 'primary.main' : 'text.primary', fontWeight: active ? 600 : 500,
        bgcolor: active ? theme.custom.selected : 'transparent', textDecoration: 'none',
        '&:hover': { bgcolor: active ? theme.custom.selected : theme.custom.hover },
        '&::before': active
          ? { content: '""', position: 'absolute', left: -12, top: 6, bottom: 6, width: 3, borderRadius: '0 3px 3px 0', bgcolor: 'primary.main' }
          : undefined,
      })}
    >
      <Icon sx={{ fontSize: 18 }} aria-hidden />
      {label}
      {hint && (
        <Typography component="span" variant="caption" color="text.secondary" sx={{ ml: 'auto', display: 'flex', alignItems: 'center', gap: 0.5, fontWeight: 400 }}>
          <LockOutlined sx={{ fontSize: 14 }} aria-hidden />
          {hint}
        </Typography>
      )}
    </Box>
  )
}

export default function Rail({ projectLabel, current, isAdmin, canEdit }) {
  // Chat is an editor feature: viewers get the restricted page, so the entry is hidden for them.
  const items = MAIN_ITEMS.filter(item => item.id !== 'chat' || canEdit)
  return (
    <Box
      component="aside"
      aria-label="Questionnaire navigation"
      sx={{
        bgcolor: 'background.paper', borderRight: 1, borderColor: 'divider', px: 1.5, py: 2.5,
        position: 'sticky', top: 0, height: '100vh', display: 'flex', flexDirection: 'column',
      }}
    >
      <Typography variant="caption" color="text.secondary" sx={{ px: 1.5 }}>{projectLabel}</Typography>
      <Typography sx={{ fontSize: 18, fontWeight: 600, px: 1.5, pt: 0.25, pb: 2.5 }}>Questionnaire</Typography>
      <Box component="nav" aria-label="Main" sx={{ display: 'flex', flexDirection: 'column', gap: '2px' }}>
        {items.map(item => <NavItem key={item.id} {...item} active={current === item.id} />)}
        {isAdmin && (
          <>
            <Box role="separator" sx={{ height: '1px', bgcolor: 'divider', mx: 0.5, my: 1.5 }} />
            <NavItem id="evaluations" label="Evaluation" Icon={FactCheckOutlined} active={current === 'evaluations'} hint="admins" />
            <NavItem id="settings" label="Settings" Icon={SettingsOutlined} active={current === 'settings'} hint="admins" />
          </>
        )}
      </Box>
    </Box>
  )
}
