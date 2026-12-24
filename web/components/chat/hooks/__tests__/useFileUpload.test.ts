import { describe, expect, it } from 'vitest'
import { ACCEPTED_FILES, isAcceptedFile } from '../useFileUpload'

describe('files a chat attachment may be', () => {
  it.each([
    'report.pdf',
    'letter.docx',
    'trips.xlsx',
    'trips.csv',
    'notes.md',
    'NOTES.MD',
    'notes.markdown',
    'readme.txt',
    'photo.jpg',
    'photo.jpeg',
    'shot.png',
    'anim.gif',
    'pic.webp',
    'a.exe.pdf',
  ])('accepts %s', (name) => {
    expect(isAcceptedFile(name)).toBe(true)
  })

  it.each([
    'run.exe',
    'run.sh',
    'script.py',
    'app.js',
    'app.ts',
    'page.html',
    'logo.svg',
    'data.json',
    'macro.xlsm',
    'macro.docm',
    'old.xls',
    'old.doc',
    'archive.zip',
    'report.pdf.exe',
    'noextension',
    'pdf',
    '',
  ])('refuses %s', (name) => {
    expect(isAcceptedFile(name)).toBe(false)
  })

  it('offers the same kinds in the file picker', () => {
    expect(ACCEPTED_FILES).toBe('.pdf,.docx,.xlsx,.csv,.md,.markdown,.txt,.jpg,.jpeg,.png,.gif,.webp')
  })
})
