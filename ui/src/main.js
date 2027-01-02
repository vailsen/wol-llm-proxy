import '@fontsource-variable/figtree'
import './app.css'
import { mount } from 'svelte'
import App from './App.svelte'

const theme = localStorage.getItem('theme')
if (theme) document.documentElement.dataset.theme = theme
mount(App, { target: document.getElementById('app') })
