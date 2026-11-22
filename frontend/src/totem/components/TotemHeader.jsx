import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import './TotemHeader.css'
import logo from '../../assets/logo.png'

const whatsappContacts = [
  { phone: '5592981230907', displayPhone: '(92) 98123-0907', label: 'Contato principal' },
  { phone: '5592984388231', displayPhone: '(92) 98438-8231', label: 'Segundo contato' },
]

function TotemHeader() {
  const [showServiceModal, setShowServiceModal] = useState(false)
  const [isServiceModalClosing, setIsServiceModalClosing] = useState(false)
  const [selectedContactIndex, setSelectedContactIndex] = useState(0)
  const closeTimeoutRef = useRef(null)
  const overlayRef = useRef(null)
  const closeButtonRef = useRef(null)
  const triggerRef = useRef(null)
  const selectedContact = whatsappContacts[selectedContactIndex]
  const whatsappUrl = `https://wa.me/${selectedContact.phone}`
  const whatsappQrCodeUrl = `https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=${encodeURIComponent(whatsappUrl)}`
  const serviceHours = 'Atendimento 24 Horas'

  const openServiceModal = () => {
    if (closeTimeoutRef.current) clearTimeout(closeTimeoutRef.current)
    setSelectedContactIndex(0)
    setIsServiceModalClosing(false)
    setShowServiceModal(true)
  }

  const closeServiceModal = () => {
    if (closeTimeoutRef.current !== null) return

    setIsServiceModalClosing(true)
    closeTimeoutRef.current = setTimeout(() => {
      setShowServiceModal(false)
      setIsServiceModalClosing(false)
      closeTimeoutRef.current = null
    }, 240)
  }

  const handleServiceKeyDown = (event) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      closeServiceModal()
      return
    }

    if (event.key !== 'Tab') return

    const buttons = event.currentTarget.querySelectorAll('button')
    const firstButton = buttons[0]
    const lastButton = buttons[buttons.length - 1]
    if (event.shiftKey && document.activeElement === firstButton) {
      event.preventDefault()
      lastButton.focus()
    } else if (!event.shiftKey && document.activeElement === lastButton) {
      event.preventDefault()
      firstButton.focus()
    }
  }

  useEffect(() => {
    return () => {
      if (closeTimeoutRef.current) clearTimeout(closeTimeoutRef.current)
    }
  }, [])

  useLayoutEffect(() => {
    if (!showServiceModal) return

    const overlay = overlayRef.current
    const trigger = triggerRef.current
    const marker = 'data-totem-service-open'
    const roots = [document.documentElement, document.body]
    const previousMarkers = roots.map(element => element.getAttribute(marker))
    const background = new Map()

    // Desativa os irmãos em cada nível, nunca um ancestral do próprio modal.
    const lockBackground = () => {
      let branch = overlay
      while (branch && branch !== document.body) {
        for (const sibling of branch.parentElement.children) {
          if (sibling === branch || background.has(sibling)) continue
          background.set(sibling, sibling.getAttribute('inert'))
          sibling.inert = true
        }
        branch = branch.parentElement
      }
    }

    roots.forEach(element => element.setAttribute(marker, ''))
    lockBackground()
    closeButtonRef.current.focus({ preventScroll: true })

    const keepFocusInside = (event) => {
      if (!overlay.contains(event.target)) {
        closeButtonRef.current?.focus({ preventScroll: true })
      }
    }
    const observer = new MutationObserver(lockBackground)
    observer.observe(document.body, { childList: true, subtree: true })
    document.addEventListener('focusin', keepFocusInside)

    return () => {
      observer.disconnect()
      document.removeEventListener('focusin', keepFocusInside)
      for (const [element, previous] of background) {
        if (previous === null) element.removeAttribute('inert')
        else element.setAttribute('inert', previous)
      }
      roots.forEach((element, index) => {
        if (previousMarkers[index] === null) element.removeAttribute(marker)
        else element.setAttribute(marker, previousMarkers[index])
      })
      if (trigger?.isConnected && !trigger.closest('[inert]')) {
        trigger.focus({ preventScroll: true })
      }
    }
  }, [showServiceModal])

  return (
    <>
      <header className="totem-header">
        <div className="totem-header-logo">
          <img
            src={logo}
            alt="Valle das Flores"
            className="totem-logo"
          />
        </div>

        <div className="totem-header-actions">
          <button
            type="button"
            className="totem-whatsapp"
            ref={triggerRef}
            onClick={openServiceModal}
          >
            <i className="fa-brands fa-whatsapp"></i>

            <div className="totem-whatsapp-text">
              <span>Atendimento 24 Horas</span>
            </div>
          </button>
        </div>
      </header>

      {showServiceModal && (
        <div
          className={`totem-service-overlay${isServiceModalClosing ? ' is-closing' : ''}`}
          ref={overlayRef}
          onClick={closeServiceModal}
          onKeyDown={handleServiceKeyDown}
        >
          <div
            className="totem-service-card"
            role="dialog"
            aria-modal="true"
            aria-labelledby="totem-service-title"
            onClick={(event) => event.stopPropagation()}
          >
            <button
              type="button"
              className="totem-service-close"
              ref={closeButtonRef}
              onClick={closeServiceModal}
              aria-label="Fechar atendimento"
            >
              <i className="fa-solid fa-xmark"></i>
            </button>

            <h2 id="totem-service-title">{serviceHours}</h2>

            <fieldset className="totem-service-options">
              <legend>Escolha um contato</legend>
              {whatsappContacts.map((contact, index) => (
                <button
                  key={contact.phone}
                  type="button"
                  aria-pressed={selectedContactIndex === index}
                  onClick={() => setSelectedContactIndex(index)}
                >
                  <span>{contact.label}</span>
                  <strong>{contact.displayPhone}</strong>
                </button>
              ))}
            </fieldset>

            <p>Escaneie o QR Code com seu celular para abrir o WhatsApp da floricultura.</p>

            <img
              key={selectedContact.phone}
              src={whatsappQrCodeUrl}
              alt={`QR Code para abrir o WhatsApp de ${selectedContact.displayPhone}`}
              className="totem-service-qr-code"
            />

            <div className="totem-service-contact" aria-live="polite" aria-atomic="true">
              <span>Número:</span>
              <strong>{selectedContact.displayPhone}</strong>
            </div>

            <p className="totem-service-help">
              Se não souber usar o QR Code, utilize o número acima.
            </p>
          </div>
        </div>
      )}
    </>
  )
}

export default TotemHeader
