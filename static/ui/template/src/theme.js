import { createTheme } from '@mui/material/styles'

const FONT = '"Montserrat", Roboto, Arial, sans-serif'
// Pill buttons, as in the Wiki and Inventory apps.
const BUTTON_RADIUS = 28

export function getThemeMode() {
  const value = new URLSearchParams(window.location.search).get('theme')
  return value === 'dark' ? 'dark' : 'light'
}

const shared = {
  success: { main: '#2AB37A' },
  warning: { main: '#E97912' },
  error: { main: '#D71616' },
}

// Tokens that MUI palette has no slot for: tinted chips, selected and hover fills.
const tokens = {
  light: {
    blueTint: '#29b8f514', greenTint: '#2bd48d14', greenInk: '#1B8A5B',
    orangeTint: '#e9791214', orangeInk: '#B05609', redTint: '#d7161614', redInk: '#D71616',
    neutral: '#41475712', selected: '#6390fe1f', hover: '#0e131d0a', blueInk: '#006DD1',
  },
  dark: {
    blueTint: 'rgba(106,232,250,0.12)', greenTint: 'rgba(42,179,122,0.16)', greenInk: '#4CD29A',
    orangeTint: 'rgba(233,121,18,0.16)', orangeInk: '#F2A15A', redTint: 'rgba(215,22,22,0.18)', redInk: '#FF7A7A',
    neutral: 'rgba(255,255,255,0.08)', selected: 'rgba(106,232,250,0.12)', hover: 'rgba(255,255,255,0.06)',
    blueInk: '#6ae8fa',
  },
}

const palettes = {
  light: {
    mode: 'light',
    ...shared,
    primary: { main: '#006DD1', light: '#2783D8', dark: '#2783D8', contrastText: '#FFFFFF' },
    background: { default: '#F8FCFF', paper: '#FFFFFF' },
    divider: '#E1E5E9',
    text: { primary: '#0E131D', secondary: '#5B5E69', disabled: '#ABB3B9' },
  },
  dark: {
    mode: 'dark',
    ...shared,
    primary: { main: '#6ae8fa', light: '#8ff0fc', dark: '#4fd2e4', contrastText: '#0E131D' },
    background: { default: '#0E131D', paper: '#181F2A' },
    divider: 'rgba(255,255,255,0.1)',
    text: { primary: '#FFFFFF', secondary: '#ADAFB7', disabled: '#6F7480' },
  },
}

export function createAppTheme(mode) {
  const custom = tokens[mode]
  return createTheme({
    palette: palettes[mode],
    custom,
    shape: { borderRadius: 8 },
    shadows: Array(25).fill('none'),
    typography: {
      fontFamily: FONT,
      fontSize: 14,
      h1: { fontSize: 24, lineHeight: '32px', fontWeight: 600 },
      h2: { fontSize: 18, lineHeight: '26px', fontWeight: 600 },
      h3: { fontSize: 14, lineHeight: 1.5, fontWeight: 600 },
      body1: { fontSize: 14, lineHeight: 1.5 },
      body2: { fontSize: 13, lineHeight: 1.5 },
      caption: { fontSize: 12, lineHeight: 1.5 },
      button: { textTransform: 'none', fontWeight: 600 },
    },
    components: {
      MuiCssBaseline: {
        styleOverrides: {
          body: { fontFamily: FONT },
          ':focus-visible': { outline: `2px solid ${palettes[mode].primary.main}`, outlineOffset: 2 },
          '@media (prefers-reduced-motion: reduce)': {
            '*, *::before, *::after': { animation: 'none !important', transition: 'none !important' },
          },
        },
      },
      MuiPaper: { defaultProps: { elevation: 0 }, styleOverrides: { root: { backgroundImage: 'none' } } },
      MuiButton: {
        defaultProps: { disableElevation: true, disableRipple: true },
        styleOverrides: {
          root: {
            height: 40, borderRadius: BUTTON_RADIUS, padding: '0 20px', textTransform: 'none', fontWeight: 600,
            // aria-disabled keeps the button focusable so its tooltip stays reachable by keyboard.
            '&[aria-disabled="true"]': {
              backgroundColor: mode === 'light' ? '#F4F5F5' : 'rgba(255,255,255,0.06)',
              borderColor: palettes[mode].divider,
              color: palettes[mode].text.disabled,
              cursor: 'not-allowed',
            },
          },
          sizeSmall: { height: 28, padding: '0 10px', fontSize: 13 },
          outlined: { borderColor: palettes[mode].divider, color: palettes[mode].text.primary },
        },
      },
      MuiOutlinedInput: {
        styleOverrides: {
          root: { borderRadius: 8, height: 36, fontSize: 14 },
          notchedOutline: { borderColor: palettes[mode].divider },
        },
      },
      MuiTableCell: {
        styleOverrides: {
          root: { padding: '10px 12px', fontSize: 13, borderBottom: `1px solid ${custom.hover}`, verticalAlign: 'top' },
          head: {
            fontSize: 12, fontWeight: 500, color: palettes[mode].text.secondary, whiteSpace: 'nowrap',
            borderBottom: `1px solid ${palettes[mode].divider}`,
          },
        },
      },
      MuiTooltip: { styleOverrides: { tooltip: { fontSize: 12, borderRadius: 8 } } },
    },
  })
}
