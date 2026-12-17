
import { useEffect, useState, useRef } from 'react'
import {
  Search,
  ShoppingBag,
  BookOpen,
  Heart,
  ArrowRight,
  Menu,
  X,
  Plus,
  Minus,
  Trash2,
  CheckCircle,
  AlertCircle
} from 'lucide-react'
import './App.css'

const categories = ['All Books']


const PENDING_PURCHASES_KEY = 'bazar.pendingPurchases.v1'

function readPendingPurchases() {
  return JSON.parse(
    sessionStorage.getItem(PENDING_PURCHASES_KEY) || '{}'
  )
}

function restorePendingCart() {
  try {
    return Object.values(readPendingPurchases())
      .map(entry => entry.book)
  } catch {
    return []
  }
}

function rememberPurchase(item) {
  const pending = readPendingPurchases()

  if (pending[item.id]) {
    return pending[item.id].requestId
  }

  const requestId = crypto.randomUUID()

  pending[item.id] = {
    requestId,
    book: { ...item, quantity: 1 }
  }

  sessionStorage.setItem(
    PENDING_PURCHASES_KEY,
    JSON.stringify(pending)
  )

  return requestId
}

function forgetPurchase(bookId, requestId) {
  const pending = readPendingPurchases()

  if (pending[bookId]?.requestId === requestId) {
    delete pending[bookId]
    sessionStorage.setItem(
      PENDING_PURCHASES_KEY,
      JSON.stringify(pending)
    )
  }
}

function App() {
  const [search, setSearch] = useState('')
  const [category, setCategory] = useState('All Books')
  const [cart, setCart] = useState(restorePendingCart)
  const [favorites, setFavorites] = useState([])
  const [mobileMenu, setMobileMenu] = useState(false)
  const [books, setBooks] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [cartOpen, setCartOpen] = useState(false)
  const [favoritesOpen, setFavoritesOpen] = useState(false)
  const [checkoutLoading, setCheckoutLoading] = useState(false)
  const checkoutBusy = useRef(false)
  const [notice, setNotice] = useState(null)

  const loadBooks = async () => {
    try {
      setLoading(true)
      setError('')

      const response = await fetch('/api/search/distributed%20systems')

      if (!response.ok) {
        throw new Error('Could not load books')
      }

      const results = await response.json()

      const detailedBooks = await Promise.all(
        results.map(async book => {
          const detailsResponse = await fetch(`/api/info/${book.id}`)

          if (!detailsResponse.ok) {
            throw new Error('Could not load book details')
          }

          return await detailsResponse.json()
        })
      )

      setBooks(detailedBooks)
    } catch (err) {
      setError('Unable to connect to the bookstore. Please try again.')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    loadBooks()
  }, [])

  const filteredBooks = books.filter(book => {
    const matchesSearch =
      book.title.toLowerCase().includes(search.toLowerCase()) ||
      book.topic.toLowerCase().includes(search.toLowerCase())

    const matchesCategory =
      category === 'All Books' || book.topic === category

    return matchesSearch && matchesCategory
  })

  const favoriteBooks = books.filter(book =>
    favorites.includes(book.id)
  )

  const cartCount = cart.reduce(
    (total, item) => total + item.quantity,
    0
  )

  const cartTotal = cart.reduce(
    (total, item) => total + Number(item.price) * item.quantity,
    0
  )

  const toggleFavorite = book => {
    setFavorites(current =>
      current.includes(book.id)
        ? current.filter(id => id !== book.id)
        : [...current, book.id]
    )
  }

  const addToCart = book => {
    if (checkoutBusy.current) return
    const existing = cart.find(item => item.id === book.id)
    const currentQuantity = existing ? existing.quantity : 0

    if (currentQuantity >= book.quantity) {
      setNotice({
        type: 'error',
        message: 'Not enough books available in stock.'
      })
      return
    }

    if (existing) {
      setCart(cart.map(item =>
        item.id === book.id
          ? { ...item, quantity: item.quantity + 1 }
          : item
      ))
    } else {
      setCart([...cart, { ...book, quantity: 1 }])
    }

    setNotice(null)
  }

  const updateCartQuantity = (bookId, change) => {
    if (checkoutBusy.current) return
    const book = books.find(item => item.id === bookId)

    setCart(cart.map(item => {
      if (item.id !== bookId) return item

      const newQuantity = item.quantity + change

      if (newQuantity <= 0) return item

      if (change > 0 && (!book || newQuantity > book.quantity)) {
        setNotice({
          type: 'error',
          message: 'Not enough books available in stock.'
        })
        return item
      }

      return { ...item, quantity: newQuantity }
    }).filter(item => item.quantity > 0))
  }

  const removeFromCart = bookId => {
    if (checkoutBusy.current) return

    if (readPendingPurchases()[bookId]) {
      setNotice({
        type: 'error',
        message: 'Retry the pending purchase before removing this book.'
      })
      return
    }

    setCart(cart.filter(item => item.id !== bookId))
  }


  const checkout = async () => {
    if (cart.length === 0 || checkoutBusy.current) return

    checkoutBusy.current = true
    setCheckoutLoading(true)
    setNotice(null)

    const purchased = []
    const failed = []

    try {
      purchaseLoop:
      for (const item of cart) {
        for (let i = 0; i < item.quantity; i++) {
          let requestId = null

          try {
            requestId = rememberPurchase(item)

            const response = await fetch(
              `/api/purchase/${item.id}`,
              {
                method: 'POST',
                headers: {
                  'Idempotency-Key': requestId
                }
              }
            )

            const result = await response.json()

            if (result.request_id !== requestId) {
              throw new Error('Unexpected purchase response')
            }

            if (!response.ok) {
              if ([400, 404, 409].includes(response.status)) {
                forgetPurchase(item.id, requestId)

                failed.push({
                  title: item.title,
                  message: result.error || 'Purchase rejected'
                })

                break
              }

              failed.push({
                title: item.title,
                message: `Purchase pending. Retry with the same request. ID: ${requestId}`
              })

              break purchaseLoop
            }

            if (!result.order_id) {
              throw new Error('Missing order ID')
            }

            forgetPurchase(item.id, requestId)

            purchased.push({
              id: item.id,
              title: item.title,
              orderId: result.order_id
            })

          } catch {
            failed.push({
              title: item.title,
              message: requestId
                ? `Purchase outcome unknown. Retry safely. ID: ${requestId}`
                : 'Unable to prepare a safe purchase.'
            })

            break purchaseLoop
          }
        }
      }

      const purchasedCounts = {}

      purchased.forEach(item => {
        purchasedCounts[item.id] =
          (purchasedCounts[item.id] || 0) + 1
      })

      setCart(currentCart =>
        currentCart.map(item => ({
          ...item,
          quantity: item.quantity -
            (purchasedCounts[item.id] || 0)
        })).filter(item => item.quantity > 0)
      )

      await loadBooks()

      if (purchased.length > 0 && failed.length === 0) {
        setNotice({
          type: 'success',
          message: `Purchase successful! ${purchased.length} order(s) completed. Order IDs: ${purchased.map(item => item.orderId).join(', ')}`
        })

        setCartOpen(false)

      } else {
        setNotice({
          type: 'error',
          message: `${purchased.length} purchase(s) completed. ${failed.map(item => `${item.title}: ${item.message}`).join('; ')}`
        })
      }

    } finally {
      checkoutBusy.current = false
      setCheckoutLoading(false)
    }
  }

  const renderBookCard = book => {
    const isFavorite = favorites.includes(book.id)

    return (
      <article className="book-card" key={book.id}>
        <div className="book-cover purple">
          <div className="cover-decoration">✦</div>
          <span className="cover-small">{book.topic}</span>
          <h3>{book.title}</h3>
          <div className="cover-bottom">BAZAR BOOK</div>

          <button
            className={`favorite-button ${isFavorite ? 'active' : ''}`}
            onClick={() => toggleFavorite(book)}
            aria-label={
              isFavorite
                ? 'Remove from favorites'
                : 'Add to favorites'
            }
            aria-pressed={isFavorite}
          >
            <Heart
              size={17}
              fill={isFavorite ? 'currentColor' : 'none'}
            />
          </button>
        </div>

        <div className="book-info">
          <h3>{book.title}</h3>
          <p>{book.topic}</p>

          <div className="book-footer">
            <div>
              <strong>${Number(book.price).toFixed(2)}</strong>
              <small>Available: {book.quantity}</small>
            </div>

            <button
              onClick={() => addToCart(book)}
              disabled={
                book.quantity <=
                cart.filter(item => item.id === book.id)
                  .reduce((total, item) => total + item.quantity, 0)
              }
              aria-label={`Add ${book.title} to cart`}
            >
              <Plus size={18} />
            </button>
          </div>
        </div>
      </article>
    )
  }

  return (
    <div className="app">
      <div className="top-bar">
        <span>Welcome to Bazar Book</span>
        <span>Read More. Discover More. Enjoy More.</span>
      </div>

      <header className="navbar">
        <a href="#home" className="brand">
          <div className="brand-icon">
            <BookOpen size={25} />
          </div>
          <div>
            <strong>Bazar <span>Book</span></strong>
            <small>READ · DISCOVER · BUY</small>
          </div>
        </a>

        <nav className={mobileMenu ? 'nav-links open' : 'nav-links'}>
          <a href="#home" onClick={() => setMobileMenu(false)}>
            Home
          </a>
          <a href="#books" onClick={() => setMobileMenu(false)}>
            Explore Books
          </a>
          <a href="#about" onClick={() => setMobileMenu(false)}>
            About Us
          </a>
        </nav>

        <div className="nav-actions">
          <button
            className="favorites-nav-button"
            onClick={() => setFavoritesOpen(true)}
            aria-label="Open favorites"
          >
            <Heart size={20} />
            <span>Favorites</span>
            <b>{favorites.length}</b>
          </button>

          <button
            className="cart-button"
            onClick={() => setCartOpen(true)}
            aria-label="Shopping cart"
          >
            <ShoppingBag size={20} />
            <span>Cart</span>
            <b>{cartCount}</b>
          </button>

          <button
            className="menu-button"
            onClick={() => setMobileMenu(!mobileMenu)}
          >
            {mobileMenu ? <X /> : <Menu />}
          </button>
        </div>
      </header>

      <main>
        <section className="hero" id="home">
          <div className="hero-content">
            <div className="eyebrow">
              <BookOpen size={16} />
              YOUR NEXT CHAPTER STARTS HERE
            </div>

            <h1>
              Find Your Next
              <span>Favorite Book.</span>
            </h1>

            <p>
              Discover stories, explore new ideas, and find the books
              that inspire your next adventure.
            </p>

            <div className="hero-buttons">
              <a href="#books" className="primary-button">
                Explore Books <ArrowRight size={18} />
              </a>
              <a href="#about" className="secondary-button">
                Discover More
              </a>
            </div>

  
            
          </div>

          <div className="hero-art">
            <div className="hero-circle"></div>
            
            <div className="book-stack">
              <div className="stack-book stack-one">
                <span>THE ART OF READING</span>
              </div>
              <div className="stack-book stack-two">
                <span>NEW IDEAS</span>
              </div>
              <div className="stack-book stack-three">
                <span>YOUR NEXT STORY</span>
              </div>
            </div>
            <div className="hero-open-book">
              <BookOpen size={100} strokeWidth={1.2} />
            </div>
            
          </div>
        </section>

        <section className="benefits">
          <div>
            <BookOpen />
            <span>
              <strong>Wide Collection</strong>
              <small>Books for every reader</small>
            </span>
          </div>
          <div>
            <ShoppingBag />
            <span>
              <strong>Easy Shopping</strong>
              <small>A simple buying experience</small>
            </span>
          </div>
          <div>
            <Heart />
            <span>
              <strong>Readers First</strong>
              <small>Made for book lovers</small>
            </span>
          </div>
        </section>

        <section className="books-section" id="books">
          <div className="section-heading">
            <div>
              <span className="section-label">OUR COLLECTION</span>
              <h2>Explore Our Books</h2>
              <p>Find something wonderful to read today.</p>
            </div>

            <div className="search-box">
              <Search size={19} />
              <input
                type="text"
                placeholder="Search books..."
                value={search}
                onChange={e => setSearch(e.target.value)}
              />
            </div>
          </div>

          <div className="category-list">
            {categories.map(item => (
              <button
                key={item}
                className={category === item ? 'category active' : 'category'}
                onClick={() => setCategory(item)}
              >
                {item}
              </button>
            ))}
          </div>

          {loading && (
            <div className="empty-state">
              <BookOpen size={35} />
              <h3>Loading books...</h3>
              <p>Please wait while we load our collection.</p>
            </div>
          )}

          {error && (
            <div className="empty-state">
              <AlertCircle size={35} />
              <h3>Something went wrong</h3>
              <p>{error}</p>
            </div>
          )}

          {!loading && !error && (
            <>
              <div className="books-grid">
                {filteredBooks.map(renderBookCard)}
              </div>

              {filteredBooks.length === 0 && (
                <div className="empty-state">
                  <BookOpen size={35} />
                  <h3>No books found</h3>
                  <p>Try another search or category.</p>
                </div>
              )}
            </>
          )}
        </section>

        <section className="about-section" id="about">
          <div className="about-icon">
            <BookOpen size={38} />
          </div>
          <div>
            <span className="section-label">OUR STORY</span>
            <h2>Every Book Opens a New World.</h2>
            <p>
              Bazar Book brings readers and stories together.
              Explore our collection and discover your next favorite read.
            </p>
          </div>
          <a href="#books" className="about-link">
            Browse Collection <ArrowRight size={17} />
          </a>
        </section>
      </main>

      <footer className="footer">
        <div className="footer-brand">
          <BookOpen size={21} /> Bazar Book
        </div>
        <p>Read · Discover · Buy</p>
        <span>© 2026 Bazar Book. All rights reserved.</span>
      </footer>

      {notice && (
        <div className={`notice ${notice.type}`}>
          {notice.type === 'success'
            ? <CheckCircle size={20} />
            : <AlertCircle size={20} />}
          <span>{notice.message}</span>
          <button onClick={() => setNotice(null)}>
            <X size={17} />
          </button>
        </div>
      )}

      {favoritesOpen && (
        <div
          className="cart-overlay"
          onClick={() => setFavoritesOpen(false)}
        >
          <div
            className="cart-panel"
            onClick={e => e.stopPropagation()}
          >
            <div className="cart-header">
              <div>
                <span className="section-label">
                  YOUR PERSONAL COLLECTION
                </span>
                <h2>My Favorites ({favorites.length})</h2>
              </div>

              <button onClick={() => setFavoritesOpen(false)}>
                <X size={22} />
              </button>
            </div>

            {favoriteBooks.length === 0 ? (
              <div className="cart-empty">
                <Heart size={42} />
                <h3>No favorite books yet</h3>
                <p>Click the heart on any book to save it here.</p>

                <button
                  className="primary-button"
                  onClick={() => {
                    setFavoritesOpen(false)
                    document.getElementById('books')?.scrollIntoView({
                      behavior: 'smooth'
                    })
                  }}
                >
                  Explore Books <ArrowRight size={17} />
                </button>
              </div>
            ) : (
              <div className="favorites-list">
                <div className="books-grid">
                  {favoriteBooks.map(renderBookCard)}
                </div>
              </div>
            )}
          </div>
        </div>
      )}

      {cartOpen && (
        <div className="cart-overlay" onClick={() => setCartOpen(false)}>
          <div
            className="cart-panel"
            onClick={e => e.stopPropagation()}
          >
            <div className="cart-header">
              <div>
                <span className="section-label">YOUR SELECTION</span>
                <h2>Shopping Cart ({cartCount})</h2>
              </div>
              <button onClick={() => setCartOpen(false)}>
                <X size={22} />
              </button>
            </div>

            {cart.length === 0 ? (
              <div className="cart-empty">
                <ShoppingBag size={42} />
                <h3>Your cart is empty</h3>
                <p>
                  Explore our collection and add your favorite books.
                </p>
                <button
                  className="primary-button"
                  onClick={() => {
                    setCartOpen(false)
                    document.getElementById('books')?.scrollIntoView({
                      behavior: 'smooth'
                    })
                  }}
                >
                  Explore Books <ArrowRight size={17} />
                </button>
              </div>
            ) : (
              <>
                <div className="cart-items">
                  {cart.map(item => (
                    <div className="cart-item" key={item.id}>
                      <div className="cart-item-icon">
                        <BookOpen size={25} />
                      </div>

                      <div className="cart-item-info">
                        <h3>{item.title}</h3>
                        <p>${Number(item.price).toFixed(2)} each</p>

                        <div className="quantity-control">
                          <button
                            onClick={() =>
                              updateCartQuantity(item.id, -1)
                            }
                          >
                            <Minus size={14} />
                          </button>
                          <span>{item.quantity}</span>
                          <button
                            onClick={() =>
                              updateCartQuantity(item.id, 1)
                            }
                          >
                            <Plus size={14} />
                          </button>
                        </div>
                      </div>

                      <div className="cart-item-side">
                        <strong>
                          ${(Number(item.price) * item.quantity).toFixed(2)}
                        </strong>
                        <button
                          className="remove-button"
                          onClick={() => removeFromCart(item.id)}
                          aria-label="Remove book"
                        >
                          <Trash2 size={17} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>

                <div className="cart-summary">
                  <div>
                    <span>Subtotal</span>
                    <strong>${cartTotal.toFixed(2)}</strong>
                  </div>
                  <div>
                    <span>Total</span>
                    <strong>${cartTotal.toFixed(2)}</strong>
                  </div>

                  <button
                    className="checkout-button"
                    onClick={checkout}
                    disabled={checkoutLoading}
                  >
                    {checkoutLoading ? 'Processing...' : 'Checkout'}
                    {!checkoutLoading && <ArrowRight size={18} />}
                  </button>

                  <p>
                    Each book purchase is processed through our Order Service.
                  </p>
                </div>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

export default App
