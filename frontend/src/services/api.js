import axios from 'axios'

export const api = axios.create({
  baseURL: 'https://floriculturavalledasfloresbackend.onrender.com',
})
