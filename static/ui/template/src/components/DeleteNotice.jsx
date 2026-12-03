import { Button, Dialog, DialogActions, DialogContent, DialogContentText, DialogTitle } from '@mui/material'

// Shown when a delete was refused because configs use the item; an admin can confirm.
// Focus starts on Keep, so a stray Enter keeps the item.
export default function DeleteNotice({ title, text, onConfirm, onCancel }) {
  return (
    <Dialog open onClose={onCancel} aria-labelledby="delete-notice-title" aria-describedby="delete-notice-body">
      <DialogTitle id="delete-notice-title">{title}</DialogTitle>
      <DialogContent>
        <DialogContentText id="delete-notice-body">{text}</DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button color="error" onClick={onConfirm}>Delete anyway</Button>
        <Button autoFocus onClick={onCancel}>Keep</Button>
      </DialogActions>
    </Dialog>
  )
}
